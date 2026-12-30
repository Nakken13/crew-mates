# -*- coding: utf-8 -*-
"""Tests for crewlib/signals.py: what `/crew-auto` is told at the end of a turn. Real store, real Git repositories."""
import pathlib
import sys

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
import crew_hook as h  # noqa: E402
import crew_tools  # noqa: E402
from crewlib import events, signals, store  # noqa: E402
from test_crew_hook import _batch_md, _git, _put, _run_stop, _sec, repo, startrepo  # noqa: E402,F401
from test_crewlib_events import no_transcript  # noqa: E402,F401 - autouse
from test_crewlib_plan import project  # noqa: E402,F401

T0 = 1_000_000.0


@pytest.fixture
def backlog(project):
    """Two batches, without Git: its processes are slow on Windows, most tests need none."""
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md", "a2.md"), _sec("B", "src/b/", "b1.md")), encoding="utf-8")
    return project


def _log(*rows, batch=None):
    """Record (event, task, session), one minute apart."""
    for minute, (event, task, session) in enumerate(rows):
        assert events.record([(event, task, session, batch)], at=T0 + 60 * minute)


def _in_history(slug):
    with h.history_file().open("a", encoding="utf-8") as fh:
        fh.write(f"\n## {slug} — 2026-12-30\n\nDone.\n")


def _signal(session="S1"):
    out = signals.cli(["next", "--session", session])
    assert out["ok"] is True and out["signal"] in signals.SIGNALS
    return out


def _commit_in(worktree, name="work.txt"):
    (pathlib.Path(worktree) / name).write_text("x\n", encoding="utf-8")
    _git(worktree, "add", name)
    assert _git(worktree, "commit", "-qm", "work").returncode == 0


# --- before a closure ---------------------------------------------------------

def test_a_session_that_opened_nothing_has_no_task(backlog):
    _log(("close", "a1", "S2"))
    assert _signal() == {"ok": True, "signal": "NO_TASK"}


def test_a_task_in_progress_is_open(backlog):
    _, dirs, _ = backlog
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _log(("start", "a1", "S1"))
    assert _signal() == {"ok": True, "signal": "TASK_OPEN", "task": "a1"}


def test_one_task_closed_and_another_still_open_is_open(backlog):
    _, dirs, _ = backlog
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _log(("start", "a1", "S1"), ("start", "b1", "S1"), ("close", "b1", "S1"))
    assert _signal() == {"ok": True, "signal": "TASK_OPEN", "task": "a1"}


@pytest.mark.parametrize("opening", ["start", "resume", "reopen"])
def test_a_task_opened_again_is_open(backlog, opening):
    _, dirs, _ = backlog
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _log(("start", "a1", "S1"), ("close", "a1", "S1"), (opening, "a1", "S1"))
    assert _signal()["signal"] == "TASK_OPEN"


def test_a_task_whose_start_was_not_recorded_is_open_all_the_same(backlog):
    """The lock knows it. Without that, a question about a2 would end in `/clear`."""
    _, dirs, _ = backlog
    _put(dirs, "CURRENT_TASKS", "a2.md")
    h.save_locks({"sessions": {"S1": {"tasks": ["a2.md"], "worktree": None, "since": h.datetime.datetime.now().isoformat()}}})
    assert _signal() == {"ok": True, "signal": "TASK_OPEN", "task": "a2"}
    _log(("start", "a1", "S1"), ("close", "a1", "S1"))
    assert _signal() == {"ok": True, "signal": "TASK_OPEN", "task": "a2"}
    assert _signal("S2")["signal"] == "NO_TASK"


def test_a_paused_task_is_not_a_closure(backlog):
    _, dirs, _ = backlog
    _put(dirs, "PAUSED", "a1.md")
    _put(dirs, "TODO", "b1.md")
    _log(("start", "a1", "S1"), ("pause", "a1", "S1"))
    assert _signal() == {"ok": True, "signal": "TASK_PAUSED", "task": "a1"}


# --- after a closure ----------------------------------------------------------

def test_a_closed_task_with_another_one_ready_is_done(backlog):
    _, dirs, _ = backlog
    _put(dirs, "TODO", "b1.md")
    _log(("start", "a1", "S1"), ("close", "a1", "S1"))
    assert _signal() == {"ok": True, "signal": "TASK_DONE", "task": "a1", "next": "b1"}


def test_a_task_to_classify_counts_as_ready(backlog):
    """`/crew-start` has it classified, then starts it."""
    _, dirs, _ = backlog
    _put(dirs, "TODO", "loose.md")
    _log(("start", "a1", "S1"), ("close", "a1", "S1"))
    assert _signal() == {"ok": True, "signal": "TASK_DONE", "task": "a1"}


def test_an_empty_backlog_ends_the_queue(backlog):
    _log(("start", "a1", "S1"), ("close", "a1", "S1"))
    assert _signal() == {"ok": True, "signal": "QUEUE_EMPTY", "task": "a1", "reason": "TODO is empty"}


def test_a_queue_with_nothing_startable_says_why(backlog):
    _, dirs, _ = backlog
    _put(dirs, "TODO", "b1.md", "# T\nBlocked by: `z.md`\n- [ ] x\n")
    _put(dirs, "PAUSED", "z.md")
    _log(("start", "a1", "S1"), ("close", "a1", "S1"))
    out = _signal()
    assert out["signal"] == "QUEUE_EMPTY" and "b1.md: blocked by z.md" in out["reason"]


def test_a_closure_whose_event_was_lost_is_seen_in_the_history(backlog):
    """The log gives up after 0.3 s on a busy store: the chain must not stop for that."""
    _, dirs, _ = backlog
    _put(dirs, "TODO", "b1.md")
    _log(("start", "a1", "S1"))
    _in_history("a1")
    assert _signal()["signal"] == "TASK_DONE"


def test_a_task_that_vanished_without_history_is_not_a_closure(backlog):
    _, dirs, _ = backlog
    _put(dirs, "TODO", "b1.md")
    _log(("start", "a1", "S1"))
    assert _signal()["signal"] == "TASK_OPEN"


# --- merged or not ------------------------------------------------------------

def test_a_closure_still_open_in_the_main_checkout_is_not_merged(backlog):
    _, dirs, _ = backlog
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "b1.md")
    _log(("start", "a1", "S1"), ("close", "a1", "S1"))
    out = _signal()
    assert out["signal"] == "TASK_NOT_MERGED" and out["task"] == "a1" and "main checkout" in out["reason"]


def test_a_branch_left_out_of_main_is_not_merged_until_it_is(startrepo):
    root, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "b1.md")
    worktree = h.start_task("a1.md", "S1")["worktree"]
    _commit_in(worktree)
    (dirs["CURRENT_TASKS"] / "a1.md").unlink()
    assert events.record([("close", "a1", "S1", "Batch A")])
    out = _signal()
    assert out["signal"] == "TASK_NOT_MERGED" and "crew/batch-a" in out["reason"]
    assert _git(root, "merge", "--ff-only", "crew/batch-a").returncode == 0
    assert _signal()["signal"] == "TASK_DONE"


def test_work_left_uncommitted_in_the_worktree_is_not_merged(startrepo):
    """`close --phase post` refuses it: no commit is missing from main, the work is."""
    _, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "b1.md")
    worktree = pathlib.Path(h.start_task("a1.md", "S1")["worktree"])
    (worktree / "work.txt").write_text("x\n", encoding="utf-8")
    (dirs["CURRENT_TASKS"] / "a1.md").unlink()
    assert events.record([("close", "a1", "S1", "Batch A")])
    out = _signal()
    assert out["signal"] == "TASK_NOT_MERGED" and "uncommitted" in out["reason"]
    (worktree / "work.txt").unlink()
    assert _signal()["signal"] == "TASK_DONE"


def test_every_task_closed_by_the_session_must_be_merged(backlog):
    _, dirs, _ = backlog
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "a2.md")
    _log(("start", "a1", "S1"), ("close", "a1", "S1"), ("start", "b1", "S1"), ("close", "b1", "S1"))
    out = _signal()
    assert (out["signal"], out["task"]) == ("TASK_NOT_MERGED", "a1")


def test_a_branch_kept_for_another_task_of_the_batch_does_not_stop_the_chain(startrepo):
    """`close --phase post` merges the batch only once its last task is closed."""
    _, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "CURRENT_TASKS", "a2.md")
    worktree = h.start_task("a1.md", "S1")["worktree"]
    _commit_in(worktree)
    (dirs["CURRENT_TASKS"] / "a1.md").unlink()
    assert events.record([("close", "a1", "S1", "Batch A")])
    assert _signal() == {"ok": True, "signal": "TASK_DONE", "task": "a1", "next": "a2"}


def test_a_git_that_fails_is_not_taken_for_a_merge(backlog, monkeypatch):
    _, dirs, _ = backlog
    _put(dirs, "TODO", "b1.md")
    _log(("start", "a1", "S1"), ("close", "a1", "S1"), batch="Batch A")
    monkeypatch.setattr(h, "_git_run", lambda *a: (1, "", "git not found"))
    out = _signal()
    assert out["signal"] == "TASK_NOT_MERGED" and "git not found" in out["reason"]


# --- through the hook, and the command ----------------------------------------

def test_the_signal_follows_a_task_from_start_to_closure(startrepo, monkeypatch, capsys):
    _, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "b1.md")
    assert _signal()["signal"] == "NO_TASK"
    assert h.start_task("a1.md", "S1")["ok"]
    _run_stop(monkeypatch, capsys)
    assert _signal()["signal"] == "TASK_OPEN"
    (dirs["CURRENT_TASKS"] / "a1.md").unlink()
    _in_history("a1")
    _run_stop(monkeypatch, capsys)
    assert _signal()["signal"] == "TASK_DONE"
    assert _signal("S2")["signal"] == "NO_TASK"  # what the session opened by /clear is told


def test_reading_the_signal_changes_nothing(backlog):
    root, dirs, _ = backlog
    _put(dirs, "TODO", "b1.md")
    _log(("start", "a1", "S1"), ("close", "a1", "S1"))
    _signal()

    def snapshot():
        return {p: p.read_bytes() for p in root.rglob("*") if p.is_file() and ".local" not in p.parts and ".git" not in p.parts}
    before = snapshot()
    _signal()
    assert snapshot() == before
    with store.open(events.tables) as st:
        assert st.read("SELECT count(*) FROM task_event") == [(2,)]


def test_an_unavailable_store_is_an_error_not_a_signal(backlog, monkeypatch):
    monkeypatch.setattr(store, "local_dir", lambda: backlog[0] / "missing" / ".local")
    out = signals.cli(["next", "--session", "S1"])
    assert out["ok"] is False and "signal" not in out and out["error"]


def test_the_mod_has_a_rule_for_every_signal():
    """One it does not know only waits: a signal renamed here would silently end the chaining."""
    mod = (CREW.parent / "hooks" / "mods" / "crew-auto.ts").read_text(encoding="utf-8")
    assert [name for name in signals.SIGNALS if f"\n  {name}: {{ reaction: " not in mod] == []


def test_it_is_a_command_and_needs_a_session(backlog, capsys):
    assert "signals" in crew_tools.commands()
    code, text = crew_tools.run(["signals", "next"])
    assert code == 1 and '"signal"' not in text
    code, _ = crew_tools.run(["signals", "next", "--session", ""])
    assert code == 1
