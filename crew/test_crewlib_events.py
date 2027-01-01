# -*- coding: utf-8 -*-
"""Tests for crewlib/events.py: the event log, the intervals computed from it, and the
points of crew_hook.py that feed it. Real databases and real Git repositories."""
import io
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
import crew_hook as h  # noqa: E402
from crewlib import events, store  # noqa: E402
from test_crew_hook import _git, _git_mv_payload, _put, _run_stop, repo, startrepo  # noqa: E402,F401

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def no_transcript(tmp_path_factory, monkeypatch):
    """Never read the transcripts of the machine running the tests."""
    folder = tmp_path_factory.mktemp("claude")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    return folder


@pytest.fixture
def crew(tmp_path, monkeypatch):
    """Main checkout reduced to what the event log needs: no Git process, they are slow on Windows."""
    ctx = tmp_path / "crew" / "CLAUDE_CONTEXT"
    ctx.mkdir(parents=True)
    monkeypatch.setattr(h, "MAIN_ROOT", tmp_path)
    monkeypatch.setattr(h, "LOCKS_FILE", ctx / "crew_lock.json")
    return tmp_path


def _log(*rows):
    """Record (seconds after T0, event, task, session)."""
    for at, event, task, session in rows:
        assert events.record([(event, task, session, "Batch A")], at=T0 + at)


def _logged():
    with store.open(events.tables) as st:
        return st.read("SELECT event, task, session FROM task_event ORDER BY id")


def _spans():
    """(task, session, start, end, state, estimated) of every interval, in seconds after T0."""
    return [(i["task"], i["session"], i["start"] - T0, None if i["end"] is None else i["end"] - T0,
             i["state"], i["estimated"]) for i in events.intervals()["intervals"]]


def _transcript(folder, session, *stamps):
    path = folder / "projects" / "some-project" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "assistant", "timestamp": s}) for s in stamps]
    path.write_text("\n".join([*lines, json.dumps({"type": "summary"}), '{"cut']), encoding="utf-8")


# --- record -----------------------------------------------------------------

def test_an_event_is_stored_with_its_session_task_batch_and_time(crew):
    assert events.record([("start", "a.md", "S1", "Batch A")], at=T0)
    with store.open(events.tables) as st:
        assert st.read("SELECT at, session, task, event, batch FROM task_event") == [(T0, "S1", "a", "start", "Batch A")]


def test_the_same_event_within_five_seconds_is_stored_once(crew):
    _log((0, "resume", "a", "S1"), (4, "resume", "a", "S1"), (4, "resume", "a", "S2"), (10, "resume", "a", "S1"))
    assert [r[2] for r in _logged()] == ["S1", "S2", "S1"]


def test_a_quick_pause_does_not_hide_the_resume_that_follows(crew):
    _log((0, "resume", "a", "S1"), (1, "pause", "a", "S1"), (2, "resume", "a", "S1"))
    assert [r[0] for r in _logged()] == ["resume", "pause", "resume"]


def test_an_already_ended_task_does_not_end_again(crew):
    """The Stop hook sees a task paused in a worktree again at every turn."""
    _log((0, "start", "a", "S1"), (10, "pause", "a", "S1"), (900, "pause", "a", "S1"))
    assert [r[0] for r in _logged()] == ["start", "pause"]


def test_repeating_the_end_of_a_task_needs_no_write(crew):
    _log((0, "start", "a", "S1"), (10, "pause", "a", "S1"))
    db = sqlite3.connect(crew / "crew" / ".local" / "crew.db", isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        assert events.record([("pause", "a.md", "S1", None)])
        assert not events.record([("close", "a.md", "S1", None)])
    finally:
        db.close()


def test_a_closed_task_is_not_paused_afterwards(crew):
    _log((0, "start", "a", "S1"), (10, "close", "a", "S1"), (900, "pause", "a", "S1"), (950, "resume", "a", "S2"))
    assert [r[0] for r in _logged()] == ["start", "close", "reopen"]


# --- intervals --------------------------------------------------------------

def test_intervals_of_a_paused_then_closed_task(crew):
    _log((0, "start", "a", "S1"), (10, "pause", "a", "S1"), (30, "resume", "a", "S1"),
         (40, "resume", "a", "S1"), (50, "close", "a", "S1"))
    assert _spans() == [("a", "S1", 0, 10, "paused", False), ("a", "S1", 30, 50, "closed", False)]
    assert events.intervals()["gaps"] == [{"session": "S1", "start": T0 + 10, "end": T0 + 30}]


def test_two_tasks_open_in_one_session_overlap(crew):
    _log((0, "start", "a", "S1"), (10, "start", "b", "S1"), (20, "close", "a", "S1"), (30, "close", "b", "S1"))
    a, b = events.intervals()["intervals"]
    assert a["overlaps"] == [{"task": "b", "session": "S1", "start": T0 + 10, "end": T0 + 20}]
    assert b["overlaps"] == [{"task": "a", "session": "S1", "start": T0 + 10, "end": T0 + 20}]
    assert events.intervals()["gaps"] == []


def test_two_sessions_on_one_task_overlap_but_unrelated_work_does_not(crew):
    _log((0, "start", "a", "S1"), (5, "resume", "a", "S2"), (6, "start", "z", "S3"),
         (10, "pause", "a", "S1"), (20, "close", "a", "S2"), (21, "close", "z", "S3"))
    a1, a2, z = events.intervals()["intervals"]
    assert [o["session"] for o in a1["overlaps"]] == ["S2"] and [o["session"] for o in a2["overlaps"]] == ["S1"]
    assert z["overlaps"] == []


def test_a_task_held_by_a_live_session_is_open(crew):
    h.save_locks({"sessions": {"S1": {"tasks": ["a.md"], "since": h.datetime.datetime.now().isoformat()}}})
    _log((0, "start", "a", "S1"))
    assert _spans() == [("a", "S1", 0, None, "open", False)]


def test_a_killed_session_ends_at_its_last_recorded_request(crew, no_transcript):
    _log((0, "start", "a", "S1"))
    _transcript(no_transcript, "S1", "1970-01-12T13:47:00.000Z", "1970-01-12T13:48:20.000Z")  # T0 + 20, T0 + 100
    assert _spans() == [("a", "S1", 0, 100, "lost", True)]


def test_a_killed_session_without_transcript_ends_at_its_last_event(crew):
    _log((0, "start", "a", "S1"), (30, "start", "b", "S1"), (40, "close", "b", "S1"))
    assert _spans()[0] == ("a", "S1", 0, 40, "lost", True)


def test_a_killed_session_never_outlives_the_closure_by_another(crew, no_transcript):
    _log((0, "start", "a", "S1"), (50, "resume", "a", "S2"), (60, "close", "a", "S2"))
    _transcript(no_transcript, "S1", "1970-01-12T13:48:20.000Z")  # T0 + 100: went on with something else
    assert _spans() == [("a", "S1", 0, 60, "closed", True), ("a", "S2", 50, 60, "closed", False)]


def test_a_task_closed_while_paused_counts_as_closed(crew):
    _log((0, "start", "a", "S1"), (10, "pause", "a", "S1"), (90, "close", "a", "S2"))
    assert _spans() == [("a", "S1", 0, 10, "closed", False)]


def test_a_clock_going_backwards_never_gives_a_negative_interval(crew):
    _log((100, "start", "a", "S1"), (40, "close", "a", "S1"))
    assert _spans() == [("a", "S1", 100, 100, "closed", True)]


def test_a_reopening_is_shown(crew):
    _log((0, "start", "a", "S1"), (10, "close", "a", "S1"), (20, "reopen", "a", "S2"), (30, "close", "a", "S2"))
    assert [i["opened_by"] for i in events.intervals()["intervals"]] == ["start", "reopen"]


def test_a_task_closed_by_anyone_is_reopened_once(crew):
    _log((0, "start", "a", "S1"), (10, "close", "a", "S1"), (20, "resume", "a", "S2"), (30, "resume", "a", "S2"))
    assert [r[0] for r in _logged()] == ["start", "close", "reopen", "resume"]


def test_a_history_entry_older_than_the_log_makes_a_reopening(crew):
    assert events.record([("resume", "a.md", "S1", None), ("resume", "b.md", "S1", None)], {"a.md"}, at=T0)
    assert events.record([("resume", "a.md", "S1", None)], {"a.md"}, at=T0 + 60)
    assert [r[:2] for r in _logged()] == [("reopen", "a"), ("resume", "b"), ("resume", "a")]


def test_a_clock_going_backwards_between_two_intervals_never_counts_time_twice(crew):
    _log((100, "start", "a", "S1"), (200, "pause", "a", "S1"), (150, "resume", "a", "S1"), (300, "close", "a", "S1"))
    assert _spans() == [("a", "S1", 100, 200, "paused", False), ("a", "S1", 200, 300, "closed", True)]


def test_the_command_reports_an_unavailable_store(crew, monkeypatch):
    _log((0, "start", "a", "S1"))
    assert events.cli(["intervals"])["ok"] is True
    monkeypatch.setattr(store, "local_dir", lambda: crew / "missing" / ".local")
    out = events.cli(["intervals"])
    assert out["ok"] is False and "unavailable" in out["error"]


# --- the hook ---------------------------------------------------------------

def _in_history(ctx, slug):
    with (ctx / "HISTORIQUE.md").open("a", encoding="utf-8") as fh:
        fh.write(f"\n## {slug} — 2026-12-23\n\nDone.\n")


def _gate(monkeypatch, command, session="S1"):
    payload = _git_mv_payload("a1.md", session)
    payload["tool_input"]["command"] = command
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    h.main()


def test_start_then_restart_then_refusal(startrepo):
    _, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    assert h.start_task("a1.md", "S1")["ok"]
    assert h.start_task("a1.md", "S1")["action"] == "resume"
    assert not h.start_task("a1.md", "S2")["ok"]
    assert _logged() == [("start", "a1", "S1"), ("resume", "a1", "S1")]


def test_a_task_moved_only_in_its_worktree_is_resumed_not_started_twice(startrepo):
    root, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    assert h.start_task("a1.md", "S1")["ok"] and h.start_task("a1.md", "S1")["ok"]
    assert [r[0] for r in _logged()] == ["start", "resume"]


def test_a_task_already_in_the_history_is_reopened(startrepo):
    _, dirs, ctx = startrepo
    _in_history(ctx, "a1")
    _put(dirs, "TODO", "a1.md")
    assert h.start_task("a1.md", "S1")["ok"]
    assert _logged() == [("reopen", "a1", "S1")]


def test_a_closed_task_put_back_directly_in_current_tasks_is_reopened(startrepo):
    _, dirs, ctx = startrepo
    _in_history(ctx, "a1")
    _put(dirs, "CURRENT_TASKS", "a1.md")
    assert h.start_task("a1.md", "S1")["action"] == "resume"
    assert _logged() == [("reopen", "a1", "S1")]


def test_the_guarded_moves_are_recorded(startrepo, monkeypatch):
    _, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    _gate(monkeypatch, "git mv crew/TODO/a1.md crew/CURRENT_TASKS/a1.md")
    os.replace(dirs["TODO"] / "a1.md", dirs["PAUSED"] / "a1.md")
    _gate(monkeypatch, "git mv crew/PAUSED/a1.md crew/CURRENT_TASKS/a1.md")
    _gate(monkeypatch, ': "crew-resume:ghost.md"')  # no such task
    _put(dirs, "CURRENT_TASKS", "a2.md")
    _gate(monkeypatch, ': "crew-resume:a2.md"')
    assert _logged() == [("start", "a1", "S1"), ("resume", "a1", "S1"), ("resume", "a2", "S1")]


def test_stop_records_the_moves_nothing_else_saw(startrepo, monkeypatch, capsys):
    _, dirs, ctx = startrepo
    for slug in ("a1.md", "a2.md"):
        _put(dirs, "TODO", slug)
    _in_history(ctx, "a2")
    _run_stop(monkeypatch, capsys)
    for slug in ("a1.md", "a2.md"):
        os.replace(dirs["TODO"] / slug, dirs["CURRENT_TASKS"] / slug)
    _run_stop(monkeypatch, capsys)
    _run_stop(monkeypatch, capsys)
    assert _logged() == [("start", "a1", "S1"), ("reopen", "a2", "S1")]


def test_stop_knows_the_batch_in_a_worktree_without_batch_file(startrepo, monkeypatch, capsys, tmp_path_factory):
    root, dirs, _ = startrepo
    main = tmp_path_factory.mktemp("main")
    (main / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    os.replace(h.BATCH_FILE, main / "crew" / "CLAUDE_BATCH.md")
    monkeypatch.setattr(h, "MAIN_ROOT", main)
    _put(dirs, "TODO", "a1.md")
    _run_stop(monkeypatch, capsys)
    os.replace(dirs["TODO"] / "a1.md", dirs["CURRENT_TASKS"] / "a1.md")
    _run_stop(monkeypatch, capsys)
    with store.open(events.tables) as st:
        assert st.read("SELECT task, batch FROM task_event") == [("a1", "Batch A")]


def test_a_started_task_is_not_recorded_again_by_stop(startrepo, monkeypatch, capsys):
    _, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    _run_stop(monkeypatch, capsys)
    assert h.start_task("a1.md", "S1")["ok"]
    _run_stop(monkeypatch, capsys)
    assert _logged() == [("start", "a1", "S1")]


def test_a_pause_and_a_closure_belong_to_the_session_that_held_the_task(startrepo, monkeypatch, capsys):
    _, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "b1.md")
    assert h.start_task("a1.md", "S1")["ok"] and h.start_task("b1.md", "S2")["ok"]
    _run_stop(monkeypatch, capsys, "S1")
    os.replace(dirs["CURRENT_TASKS"] / "a1.md", dirs["PAUSED"] / "a1.md")
    (dirs["CURRENT_TASKS"] / "b1.md").unlink()
    _in_history(ctx, "b1")
    _run_stop(monkeypatch, capsys, "S3")
    assert sorted(_logged()[2:]) == [("close", "b1", "S2"), ("pause", "a1", "S1")]


def test_a_paused_task_moved_back_by_hand_is_resumed(startrepo, monkeypatch, capsys):
    """A paused task keeps its lock: holding it does not mean the resume was recorded."""
    _, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    assert h.start_task("a1.md", "S1")["ok"]
    _run_stop(monkeypatch, capsys)
    for source, target in (("CURRENT_TASKS", "PAUSED"), ("PAUSED", "CURRENT_TASKS")):
        os.replace(dirs[source] / "a1.md", dirs[target] / "a1.md")
        _run_stop(monkeypatch, capsys)
    assert _logged() == [("start", "a1", "S1"), ("pause", "a1", "S1"), ("resume", "a1", "S1")]


def test_a_task_that_leaves_without_history_is_paused_not_closed(startrepo, monkeypatch, capsys):
    _, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    assert h.start_task("a1.md", "S1")["ok"]
    _run_stop(monkeypatch, capsys)
    os.replace(dirs["CURRENT_TASKS"] / "a1.md", dirs["TODO"] / "a1.md")
    _run_stop(monkeypatch, capsys)
    assert _logged()[1:] == [("pause", "a1", "S1")]


def test_a_reopened_task_sent_back_to_the_backlog_is_not_closed(startrepo, monkeypatch, capsys):
    _, dirs, ctx = startrepo
    _in_history(ctx, "a1")
    _git(startrepo[0], "commit", "-qam", "closed once")
    _put(dirs, "TODO", "a1.md")
    assert h.start_task("a1.md", "S1")["ok"]
    _run_stop(monkeypatch, capsys)
    os.replace(dirs["CURRENT_TASKS"] / "a1.md", dirs["TODO"] / "a1.md")
    _run_stop(monkeypatch, capsys)
    assert _logged() == [("reopen", "a1", "S1"), ("pause", "a1", "S1")]


def test_two_tasks_of_a_batch_closed_in_the_worktree_before_the_merge(startrepo, monkeypatch, capsys):
    """Until the batch is merged, the main checkout still shows the closed task in TODO/."""
    root, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "a2.md")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    crew_dir = pathlib.Path(h.start_task("a1.md", "S1")["worktree"]) / "crew"
    _run_stop(monkeypatch, capsys)
    (crew_dir / "CURRENT_TASKS" / "a1.md").unlink()
    _in_history(crew_dir / "CLAUDE_CONTEXT", "a1")
    _run_stop(monkeypatch, capsys)
    assert h.start_task("a2.md", "S1")["ok"]
    _run_stop(monkeypatch, capsys)
    _run_stop(monkeypatch, capsys, "S1", "SessionEnd")
    assert _logged() == [("start", "a1", "S1"), ("close", "a1", "S1"), ("start", "a2", "S1"), ("pause", "a2", "S1")]


def test_a_worktree_closure_counts_while_main_still_shows_the_task_in_progress(startrepo, monkeypatch, capsys):
    """Tracked task committed in CURRENT_TASKS/: the main checkout keeps it there until the merge."""
    root, dirs, _ = startrepo
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    crew_dir = pathlib.Path(h.start_task("a1.md", "S1")["worktree"]) / "crew"
    (crew_dir / "CURRENT_TASKS" / "a1.md").unlink()
    _in_history(crew_dir / "CLAUDE_CONTEXT", "a1")
    _run_stop(monkeypatch, capsys)
    assert _logged() == [("resume", "a1", "S1"), ("close", "a1", "S1")]


def test_an_untracked_reopened_task_in_progress_is_not_closed_by_its_old_entry(startrepo, monkeypatch, capsys):
    root, dirs, ctx = startrepo
    _in_history(ctx, "a1")
    _git(root, "commit", "-qam", "closed once")
    _put(dirs, "TODO", "a1.md")
    assert h.start_task("a1.md", "S1")["ok"]
    _run_stop(monkeypatch, capsys)
    assert _logged() == [("reopen", "a1", "S1")]


def test_the_end_of_a_session_pauses_its_tasks_only(startrepo, monkeypatch, capsys):
    _, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "b1.md")
    assert h.start_task("a1.md", "S1")["ok"] and h.start_task("b1.md", "S2")["ok"]
    _run_stop(monkeypatch, capsys, "S1", "SessionEnd")
    assert _logged()[2:] == [("pause", "a1", "S1")]


def test_the_whole_life_of_two_tasks_in_two_worktrees(startrepo, monkeypatch, capsys):
    """Tracked tasks: every move happens in the worktree, the main checkout never sees them."""
    root, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "b1.md")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    clock = [T0]
    monkeypatch.setattr(events, "_now", lambda: clock[0])
    crews = {}

    def at(seconds, action):
        clock[0] = T0 + seconds
        return action()

    for seconds, slug, session in ((0, "a1.md", "S1"), (10, "b1.md", "S2")):
        crews[slug] = pathlib.Path(at(seconds, lambda: h.start_task(slug, session))["worktree"]) / "crew"
    assert crews["a1.md"] != crews["b1.md"]
    a = crews["a1.md"]
    (a / "PAUSED").mkdir(exist_ok=True)
    os.replace(a / "CURRENT_TASKS" / "a1.md", a / "PAUSED" / "a1.md")
    at(20, lambda: _run_stop(monkeypatch, capsys, "S1"))
    at(30, lambda: _run_stop(monkeypatch, capsys, "S1"))
    at(40, lambda: _gate(monkeypatch, "git mv crew/PAUSED/a1.md crew/CURRENT_TASKS/a1.md"))
    os.replace(a / "PAUSED" / "a1.md", a / "CURRENT_TASKS" / "a1.md")
    for seconds, slug, session in ((50, "a1.md", "S1"), (60, "b1.md", "S2")):
        (crews[slug] / "CURRENT_TASKS" / slug).unlink()
        (dirs["TODO"] / slug).unlink()  # the branch is merged: gone from the main checkout too
        _in_history(crews[slug] / "CLAUDE_CONTEXT", slug[:-3])
        at(seconds, lambda: _run_stop(monkeypatch, capsys, session))
    assert _spans() == [("a1", "S1", 0, 20, "paused", False), ("b1", "S2", 10, 60, "closed", False),
                        ("a1", "S1", 40, 50, "closed", False)]


# --- the hook never depends on the events ------------------------------------

@pytest.mark.parametrize("known", [True, False], ids=["existing database", "first use"])
def test_a_locked_database_changes_neither_the_answer_nor_the_wait(startrepo, known):
    root, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")
    assert h.start_task("a1.md", "S1")["ok"]
    expected = h.start_task("a1.md", "S1")
    if not known:
        shutil.rmtree(root / "crew" / ".local")
        with store.open():
            pass
    db = sqlite3.connect(root / "crew" / ".local" / "crew.db", isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        before = time.monotonic()
        h._record_events(lambda: [("resume", "a1.md", "S1", "Batch A")])
        assert time.monotonic() - before < 1
        assert h.start_task("a1.md", "S1") == expected
    finally:
        db.close()


def test_a_broken_package_is_ignored(startrepo, monkeypatch):
    _, dirs, _ = startrepo
    _put(dirs, "TODO", "a1.md")

    def broken(*args, **kw):
        raise sqlite3.ProgrammingError("bug")
    monkeypatch.setattr(events, "record", broken)
    assert h.start_task("a1.md", "S1")["ok"]
    monkeypatch.setitem(sys.modules, "crewlib.events", None)  # import refused
    assert h._crewlib("events") is None
    assert h.start_task("a1.md", "S1")["ok"]


def test_the_hook_run_as_a_script_is_not_executed_twice(tmp_path):
    """It runs as `__main__`: crewlib must find that module, not import the file again."""
    crew = tmp_path / "projét" / "crew"
    (crew / "CLAUDE_CONTEXT").mkdir(parents=True)
    shutil.copytree(CREW / "crewlib", crew / "crewlib", ignore=shutil.ignore_patterns("__pycache__"))
    source = (CREW / "crew_hook.py").read_text(encoding="utf-8")
    probe = ("import crewlib\ndef where():\n    import sys\n"
             "    return crewlib._hook() is sys.modules['__main__'], str(crewlib.main_root())\n")
    (crew / "crewlib" / "probe.py").write_text(probe, encoding="utf-8")
    head, _, _ = source.partition('\nif __name__ == "__main__":')
    (crew / "crew_hook.py").write_text(head + "\nprint(json.dumps(_crewlib('probe').where()))\n", encoding="utf-8")
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(crew.parent)}
    r = subprocess.run([sys.executable, str(crew / "crew_hook.py")], env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    same, main = json.loads(r.stdout)
    assert same and pathlib.Path(main) == crew.parent


def test_the_guard_on_edits_imports_no_crewlib_module(tmp_path):
    (tmp_path / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    code = ("import sys\nimport crew_hook\ncrew_hook.main()\n"
            "print(sorted(m for m in sys.modules if m.startswith('crewlib') or m == 'sqlite3'))\n")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "session_id": "S1",
               "tool_input": {"file_path": str(tmp_path / "a.py")}}
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(tmp_path), "PYTHONPATH": str(CREW)}
    r = subprocess.run([sys.executable, "-c", code], env=env, input=json.dumps(payload),
                       capture_output=True, text=True, timeout=60)
    assert (r.returncode, r.stdout.strip()) == (0, "[]"), r.stderr
    assert not (tmp_path / "crew" / ".local").exists()
