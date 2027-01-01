# -*- coding: utf-8 -*-
"""Tests for crew_hook.py. No pytest suite existed before (checked -
the only existing validation = the crew/TESTS/IA|DEV/ checklists, not
automated). Focuses on auto_commit_closure (task
hook-auto-commit-cloture-tache): each test builds an isolated temporary
git repo (never the real repo) and monkeypatches the module-level
constants of crew_hook to point to it, before calling the
real function — no mock on subprocess/git, real behavior verified."""
import concurrent.futures
import datetime
import io
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

import shutil
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import crew_hook as h


def _git(root, *args):
    return subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, stdin=subprocess.DEVNULL)


def _last_commit_message(root):
    r = _git(root, "log", "-1", "--format=%s")
    return r.stdout.strip()


def _last_commit_files(root):
    r = _git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")
    return sorted(r.stdout.strip().splitlines())


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """Temporary git repo with the minimal crew/ tree, HEAD already
    set (initial commit), and the crew_hook constants monkeypatched
    to point to it for the duration of the test."""
    root = tmp_path
    crew = root / "crew"
    ctx = crew / "CLAUDE_CONTEXT"
    dirs = {
        "PROBLEMS": crew / "PROBLEMS",
        "TODO": crew / "TODO",
        "ICEBOX": crew / "ICEBOX",
        "CURRENT_TASKS": crew / "CURRENT_TASKS",
        "PAUSED": crew / "PAUSED",
        "TESTS": crew / "TESTS",
        "TESTS/IA": crew / "TESTS" / "IA",
        "TESTS/DEV": crew / "TESTS" / "DEV",
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    ctx.mkdir(parents=True, exist_ok=True)
    (ctx / "HISTORIQUE.md").write_text("# Historique\n\n", encoding="utf-8")
    for d in dirs.values():
        (d / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    batch_file = crew / "CLAUDE_BATCH.md"
    batch_file.write_text("# Batching\n", encoding="utf-8")
    changelog = ctx / "CHANGELOG_TACHES.md"
    changelog.write_text("# Changelog\n", encoding="utf-8")
    batch_locks_md = ctx / "BATCH_LOCKS.md"
    locks_file = ctx / "crew_lock.json"
    locks_mutex = ctx / ".crew_lock.mutex"

    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@test.local")
    _git(root, "config", "user.name", "test")
    # BATCH_LOCKS.md is gitignored and never tracked in the real repo (see
    # root .gitignore) but regenerated every turn by regen_batch_locks_md
    # -> always exists on disk in practice. Reproduce that here, otherwise the
    # fixture would diverge from reality and mask a real bug (see code
    # review: _closure_commit_scope must filter ignored-and-
    # never-tracked paths, not only never-tracked-and-absent paths).
    (root / ".gitignore").write_text("crew/CLAUDE_CONTEXT/BATCH_LOCKS.md\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    batch_locks_md.write_text("# Locks\n", encoding="utf-8")

    monkeypatch.setattr(h, "ROOT", root)
    monkeypatch.setattr(h, "CREW", crew)
    monkeypatch.setattr(h, "DIRS", dirs)
    monkeypatch.setattr(h, "CTX", ctx)
    # SNAP is computed ONCE at import (`SNAP = CTX / ".task_state.json"`
    # with the real CTX): re-patching `h.CTX` alone does not recompute it. Without this
    # monkeypatch, any test calling `h.main()` reads/writes the real
    # `.task_state.json` of the project instead of the isolated tmp_path (real bug found
    # while writing the PAUSED tests: `main()` had clobbered the real snapshot).
    monkeypatch.setattr(h, "SNAP", ctx / ".task_state.json")
    # Same trap as SNAP: HISTORIQUE/HISTORIQUE_ARCHIVE are computed once
    # at import from the real CTX. Without this monkeypatch,
    # _closure_commit_scope (via HISTORIQUE_ARCHIVE) crashes with "not in the
    # subpath" as soon as ROOT points to tmp_path (real bug found while writing
    # rotate_historique).
    monkeypatch.setattr(h, "BATCH_FILE", batch_file)
    monkeypatch.setattr(h, "BATCH_LOCKS_MD", batch_locks_md)
    monkeypatch.setattr(h, "LOCKS_FILE", locks_file)
    monkeypatch.setattr(h, "LOCKS_MUTEX", locks_mutex)
    monkeypatch.setattr(h, "MAIN_ROOT", root)
    monkeypatch.setattr(h, "IGNORED_FILE", ctx / "crew_ignored.json", raising=False)
    monkeypatch.setattr(h, "CHECKPOINT_WAIT_SEC", 60, raising=False)  # a loaded machine must not make a test fail
    return root, dirs, ctx


def _simulate_closure(root, dirs, ctx, slug, heading=None):
    """Simulates what the hook has already done before calling auto_commit_closure:
    the CURRENT_TASKS/<slug>.md file disappears (it was tracked), HISTORIQUE.md
    gains an entry. Both changes are left UNSTAGED,
    like a real hook turn (auto_commit_closure must stage them itself)."""
    task_file = dirs["CURRENT_TASKS"] / f"{slug}.md"
    task_file.write_text(f"# {slug}\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", f"seed: {slug} in CURRENT_TASKS")
    task_file.unlink()
    histo = ctx / "HISTORIQUE.md"
    histo.write_text(histo.read_text(encoding="utf-8") + f"\n## {heading or slug}\nWhat: done.\n", encoding="utf-8")


def test_auto_commit_closure_creates_commit_with_scope_and_message(repo):
    root, dirs, ctx = repo
    slug = "my-task"
    _simulate_closure(root, dirs, ctx, slug)

    h.auto_commit_closure({f"{slug}.md"}, datetime.datetime(2026, 8, 22, 23, 0, 0))

    assert _git(root, "diff", "--cached", "--quiet").returncode == 0, "nothing must remain staged after the commit"
    msg = _last_commit_message(root)
    assert slug in msg, msg
    files = _last_commit_files(root)
    assert "crew/CLAUDE_CONTEXT/HISTORIQUE.md" in files
    assert f"crew/CURRENT_TASKS/{slug}.md" in files
    assert "crew/CLAUDE_CONTEXT/BATCH_LOCKS.md" not in files, \
        "BATCH_LOCKS.md is gitignored/never tracked -> must never be offered to git add"


def test_auto_commit_closure_ignores_gitignored_regenerated_file(repo):
    """Regression: BATCH_LOCKS.md is regenerated on disk every turn by
    regen_batch_locks_md but is gitignored/never tracked — an explicit `git add`
    on it is refused by git and used to make the WHOLE `git add` fail
    (no commit was ever created, silently, in the real repo)."""
    root, dirs, ctx = repo
    slug = "my-task"
    _simulate_closure(root, dirs, ctx, slug)
    assert (ctx / "BATCH_LOCKS.md").exists()  # regenerated by the "hook", never tracked

    sha_before = _git(root, "rev-parse", "HEAD").stdout.strip()
    h.auto_commit_closure({f"{slug}.md"}, datetime.datetime(2026, 8, 22, 23, 0, 0))
    sha_after = _git(root, "rev-parse", "HEAD").stdout.strip()

    assert sha_before != sha_after, "the commit must succeed despite the gitignored BATCH_LOCKS.md present on disk"


def test_auto_commit_closure_never_sweeps_unrelated_staged_changes(repo):
    """Regression: the commit must NEVER sweep up a file already staged
    by the user outside the computed crew/ scope — this is exactly the
    incident (backend config committed/pushed without review) that this
    feature exists to prevent."""
    root, dirs, ctx = repo
    slug = "my-task"
    _simulate_closure(root, dirs, ctx, slug)

    unrelated = root / "app_config.py"
    unrelated.write_text("PORT = 8080\n", encoding="utf-8")
    _git(root, "add", "--", "app_config.py")

    h.auto_commit_closure({f"{slug}.md"}, datetime.datetime(2026, 8, 22, 23, 0, 0))

    files = _last_commit_files(root)
    assert "app_config.py" not in files, "a file outside crew/ already staged by the user must never be committed"
    still_staged = _git(root, "diff", "--cached", "--name-only", "--", "app_config.py").stdout.strip()
    assert still_staged == "app_config.py", \
        "the user's file must stay staged as is, untouched by the closure commit"


def test_auto_commit_closure_only_includes_slugs_with_matching_histo_entry(repo):
    """2 tasks finish the same turn, only one has a real matching
    HISTORIQUE.md entry (the other: CURRENT_TASKS file gone
    without real history logging, e.g. manual deletion) -> only the
    first must appear in the commit, not just 'HISTORIQUE.md changed
    somewhere' (per-slug detection, not global)."""
    root, dirs, ctx = repo
    real_slug, fake_slug = "real-task", "fake-task"
    fake_task_file = dirs["CURRENT_TASKS"] / f"{fake_slug}.md"
    fake_task_file.write_text(f"# {fake_slug}\n", encoding="utf-8")
    _git(root, "add", "--", str(fake_task_file.relative_to(root)).replace("\\", "/"))
    _git(root, "commit", "-qm", f"seed: {fake_slug}")
    fake_task_file.unlink()
    _simulate_closure(root, dirs, ctx, real_slug)  # touches HISTORIQUE.md AFTER, unstaged

    h.auto_commit_closure({f"{real_slug}.md", f"{fake_slug}.md"}, datetime.datetime(2026, 8, 22, 23, 0, 0))

    msg = _last_commit_message(root)
    assert real_slug in msg and fake_slug not in msg, msg
    files = _last_commit_files(root)
    assert f"crew/CURRENT_TASKS/{fake_slug}.md" not in files


def test_auto_commit_closure_idempotent_no_new_commit_without_new_closure(repo):
    root, dirs, ctx = repo
    slug = "my-task"
    _simulate_closure(root, dirs, ctx, slug)
    h.auto_commit_closure({f"{slug}.md"}, datetime.datetime(2026, 8, 22, 23, 0, 0))
    sha_after_first = _git(root, "rev-parse", "HEAD").stdout.strip()

    h.auto_commit_closure({f"{slug}.md"}, datetime.datetime(2026, 8, 22, 23, 5, 0))
    sha_after_second = _git(root, "rev-parse", "HEAD").stdout.strip()

    assert sha_after_first == sha_after_second, "a second call without a new closure must commit nothing"


def test_auto_commit_closure_swallows_commit_failure(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    slug = "my-task"
    _simulate_closure(root, dirs, ctx, slug)

    hooks_dir = root / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    pre_commit = hooks_dir / "pre-commit"
    pre_commit.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    pre_commit.chmod(0o755)

    sha_before = _git(root, "rev-parse", "HEAD").stdout.strip()
    h.auto_commit_closure({f"{slug}.md"}, datetime.datetime(2026, 8, 22, 23, 0, 0))
    sha_after = _git(root, "rev-parse", "HEAD").stdout.strip()

    assert sha_before == sha_after, "a rejecting pre-commit hook must produce no commit"
    assert "auto-commit" in capsys.readouterr().err.lower()


def test_auto_commit_closure_no_op_when_finished_empty(repo):
    root, dirs, ctx = repo
    sha_before = _git(root, "rev-parse", "HEAD").stdout.strip()

    h.auto_commit_closure(set(), datetime.datetime(2026, 8, 22, 23, 0, 0))

    sha_after = _git(root, "rev-parse", "HEAD").stdout.strip()
    assert sha_before == sha_after


def _git_mv_command(slug):
    return f"git mv crew/TODO/{slug} crew/CURRENT_TASKS/{slug}"


def _git_mv_payload(slug, session_id="S1"):
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "session_id": session_id,
        "tool_input": {"command": _git_mv_command(slug)},
    }


def _write_single_task_batch(dirs, header="Batch Zone1", zone="zone1/", slugs=("my-task.md",)):
    """Writes CLAUDE_BATCH.md with a single batch section containing
    `slugs`, and creates the first slug in TODO/ (source file of the `git mv`
    that the gate_pretooluse tests simulate)."""
    refs = "\n".join(f"- `{s}`" for s in slugs)
    h.BATCH_FILE.write_text(
        f"# Batching\n\n## {header}\n\nZone : `{zone}`\n\n{refs}\n",
        encoding="utf-8",
    )
    (dirs["TODO"] / slugs[0]).write_text(f"# {slugs[0]}\n", encoding="utf-8")


def _write_other_session_lock(root, tasks, session_id="OTHER"):
    """Pre-fills crew_lock.json with a concurrent session already holding
    `tasks`, via the module's canonical write (`save_locks`) rather than
    hand-written JSON. `since` relative to the real time (not a
    frozen date): purge_stale_locks purges anything beyond LOCK_TTL (6h)
    relative to `datetime.datetime.now()` at test time, a frozen date
    would eventually exceed that threshold and break the test permanently."""
    since = (datetime.datetime.now() - datetime.timedelta(minutes=5)).isoformat()
    h.save_locks({"sessions": {session_id: {
        "batch": "Batch Zone1",
        "tasks": list(tasks),
        "worktree": f"../{root.name}-batch-zone1",
        "branch": "crew/batch-zone1",
        "since": since,
    }}})


def test_gate_pretooluse_git_mv_registers_lock_immediately_from_worktree(repo):
    """Core of the bug: from a batch worktree, the `git mv` TODO->CURRENT_TASKS
    must no longer wait for the next Stop turn to lock the task —
    gate_pretooluse must write crew_lock.json before the mv even runs."""
    root, dirs, ctx = repo
    slug = "my-task.md"
    _write_single_task_batch(dirs, slugs=(slug,))

    h.gate_pretooluse(_git_mv_payload(slug))  # must not raise SystemExit

    info = h.load_locks()["sessions"]["S1"]
    assert info["tasks"] == [slug]
    assert info["batch"] == "Batch Zone1"
    assert info["worktree"] == f"../{root.name}-batch-zone1"
    assert info["branch"] == "crew/batch-zone1"


def test_gate_pretooluse_git_mv_regenerates_batch_locks_md_immediately(repo):
    """Same scenario, but checks that BATCH_LOCKS.md (human doc) also reflects
    the lock right away, without waiting for an extra Stop turn."""
    root, dirs, ctx = repo
    slug = "my-task.md"
    _write_single_task_batch(dirs, slugs=(slug,))

    h.gate_pretooluse(_git_mv_payload(slug))

    content = (ctx / "BATCH_LOCKS.md").read_text(encoding="utf-8")
    assert f"🔒 `{slug}`" in content
    assert "session `S1`" in content


def test_gate_pretooluse_git_mv_blocks_when_same_slug_already_locked(repo):
    """Another session already holds EXACTLY this slug (not just a
    batch neighbour) -> must block, even if check_batch_collisions (which only
    looks at neighbours) would not have caught it on its own."""
    root, dirs, ctx = repo
    slug = "my-task.md"
    _write_single_task_batch(dirs, slugs=(slug,))
    _write_other_session_lock(root, [slug])

    with pytest.raises(SystemExit) as exc:
        h.gate_pretooluse(_git_mv_payload(slug))
    assert exc.value.code == 2

    locks = h.load_locks()
    assert "S1" not in locks["sessions"], "the blocked session must not be registered"
    assert locks["sessions"]["OTHER"]["tasks"] == [slug]


def test_gate_pretooluse_git_mv_toctou_blocks_on_fresh_reload(repo, monkeypatch):
    """Simulates the race: the first read of `locks` in gate_pretooluse
    (before the mutex) is stale (empty), but ANOTHER session has already set
    its lock on the batch neighbour in the meantime. The fresh re-check
    under mutex must still block."""
    root, dirs, ctx = repo
    slug_a, slug_b = "a.md", "b.md"
    _write_single_task_batch(dirs, slugs=(slug_a, slug_b))
    _write_other_session_lock(root, [slug_b])

    orig_load_locks = h.load_locks
    calls = {"n": 0}

    def stale_then_real_load_locks():
        calls["n"] += 1
        if calls["n"] == 1:
            return {"sessions": {}}  # stale read, before the concurrent write
        return orig_load_locks()

    monkeypatch.setattr(h, "load_locks", stale_then_real_load_locks)

    with pytest.raises(SystemExit) as exc:
        h.gate_pretooluse(_git_mv_payload(slug_a))
    assert exc.value.code == 2

    locks = orig_load_locks()
    assert "S1" not in locks["sessions"]


def test_gate_pretooluse_git_mv_then_stop_started_loop_is_idempotent(repo):
    """The Stop `started` loop (documented fallback, see main()) replays
    the registration for the same task/session after the fact: it must not
    duplicate the entry nor overwrite batch/worktree/branch."""
    root, dirs, ctx = repo
    slug = "my-task.md"
    _write_single_task_batch(dirs, slugs=(slug,))
    h.gate_pretooluse(_git_mv_payload(slug))

    locks = h.load_locks()
    sections = h.load_sections()
    later = datetime.datetime(2026, 8, 22, 23, 30, 0)
    h._register_task_lock(slug, "S1", locks, later, sections)
    h.save_locks(locks)

    locks = h.load_locks()
    info = locks["sessions"]["S1"]
    assert info["tasks"] == [slug]
    assert info["batch"] == "Batch Zone1"
    assert info["worktree"] == f"../{root.name}-batch-zone1"


def test_stop_started_fallback_does_not_steal_lock_from_other_session(repo, monkeypatch, capsys):
    """Root cause of the "multi-session collisions" bug reported by
    the user: `.task_state.json` (SNAP) is a SINGLE file shared
    by all the sessions working in the same checkout (no
    dedicated worktree). A session S2 running for the first time therefore
    sees an empty `prev`, and EVERY file already in CURRENT_TASKS/ (including
    a task started by ANOTHER session S1, already properly
    locked via gate_pretooluse) looks "started" to it. The
    main() fallback must NOT steal that lock: `_slug_session_map`
    must be consulted before `_register_task_lock` to leave the task to
    its real owner."""
    root, dirs, ctx = repo
    slug = "my-task.md"
    _write_single_task_batch(dirs, slugs=(slug,))
    h.gate_pretooluse(_git_mv_payload(slug, session_id="S1"))  # S1 starts cleanly
    (dirs["TODO"] / slug).unlink()
    (dirs["CURRENT_TASKS"] / slug).write_text(f"# {slug}\n", encoding="utf-8")

    _run_stop(monkeypatch, capsys, session_id="S2")  # S2's 1st Stop turn: shared prev empty

    locks = h.load_locks()
    assert locks["sessions"]["S1"]["tasks"] == [slug], "S1 must remain the sole owner of the lock"
    assert slug not in locks["sessions"].get("S2", {}).get("tasks", []), (
        "S2 must not take over a task already locked by another active session"
    )


def test_stop_started_fallback_mis_attribution_does_not_trigger_false_batch_collision(repo, monkeypatch, capsys):
    """Same mis-attribution as the previous test, but via a second
    unfiltered consumer of `started`: `check_batch_collisions` does NOT
    check that `f` belongs to the current session, only that the batch
    NEIGHBOURS of `f` are not locked by another session.
    A session S2 whose 1st Stop turn wrongly mis-attributes `task-a.md`
    (already started by S1) would thus be blocked for a "collision" with
    `task-b.md` (locked by a 3rd session) even though S2 never
    started anything itself."""
    root, dirs, ctx = repo
    slug_a, slug_b = "task-a.md", "task-b.md"
    _write_single_task_batch(dirs, slugs=(slug_a, slug_b))
    h.gate_pretooluse(_git_mv_payload(slug_a, session_id="S1"))  # S1 starts task-a cleanly
    (dirs["TODO"] / slug_a).unlink()
    (dirs["CURRENT_TASKS"] / slug_a).write_text(f"# {slug_a}\n", encoding="utf-8")
    # _write_other_session_lock() OVERWRITES the whole crew_lock.json (save_locks replaces
    # the entire file): calling it here would erase the S1 lock set right
    # above. So we merge directly into the existing locks to
    # add the batch neighbour locked by a 3rd session.
    locks = h.load_locks()
    since = (datetime.datetime.now() - datetime.timedelta(minutes=5)).isoformat()
    locks["sessions"]["OTHER"] = {
        "batch": "Batch Zone1", "tasks": [slug_b],
        "worktree": f"../{root.name}-batch-zone1", "branch": "crew/batch-zone1", "since": since,
    }
    h.save_locks(locks)

    decision = _run_stop(monkeypatch, capsys, session_id="S2")  # S2's 1st Stop turn: started nothing

    assert decision is None or decision.get("decision") != "block", (
        "S2 must not be blocked for a batch collision caused by a task "
        f"it never started (shared SNAP mis-attribution): {decision}"
    )


def test_auto_commit_closure_no_op_when_finished_but_historique_untouched(repo):
    """finished non-empty but HISTORIQUE.md not modified (e.g. manual
    deletion of the file without going through the crew closure) -> no commit."""
    root, dirs, ctx = repo
    slug = "my-task"
    task_file = dirs["CURRENT_TASKS"] / f"{slug}.md"
    task_file.write_text(f"# {slug}\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", f"seed: {slug}")
    task_file.unlink()
    sha_before = _git(root, "rev-parse", "HEAD").stdout.strip()

    h.auto_commit_closure({f"{slug}.md"}, datetime.datetime(2026, 8, 22, 23, 0, 0))

    sha_after = _git(root, "rev-parse", "HEAD").stdout.strip()
    assert sha_before == sha_after


def test_throttle_warnings_emits_new_warning_and_records_it(monkeypatch):
    monkeypatch.setattr(h, "MAIN_ROOT", h.ROOT)  # `batch` key = main checkout case
    locks = {"sessions": {}}
    now = datetime.datetime(2026, 8, 29, 10, 0, 0)
    due = h._throttle_warnings("batch", ["[batch] warning A"], locks, now)
    assert due == ["[batch] warning A"]
    assert locks["warned"]["batch"]["[batch] warning A"] == now.isoformat()


def test_throttle_warnings_suppresses_repeat_within_cooldown():
    locks = {"sessions": {}}
    t0 = datetime.datetime(2026, 8, 29, 10, 0, 0)
    h._throttle_warnings("batch", ["[batch] warning A"], locks, t0)
    t1 = t0 + datetime.timedelta(minutes=5)
    due = h._throttle_warnings("batch", ["[batch] warning A"], locks, t1)
    assert due == []


def test_throttle_warnings_re_emits_after_cooldown_elapsed():
    locks = {"sessions": {}}
    t0 = datetime.datetime(2026, 8, 29, 10, 0, 0)
    h._throttle_warnings("batch", ["[batch] warning A"], locks, t0)
    t1 = t0 + datetime.timedelta(minutes=h.WARNING_COOLDOWN_MINUTES + 1)
    due = h._throttle_warnings("batch", ["[batch] warning A"], locks, t1)
    assert due == ["[batch] warning A"]


def test_throttle_warnings_drops_state_for_resolved_warning(monkeypatch):
    monkeypatch.setattr(h, "MAIN_ROOT", h.ROOT)  # `batch` key = main checkout case
    """A condition that has disappeared (task categorized, overlap resolved) must
    not leave a dead entry growing locks['warned'] indefinitely,
    and if it reappears later it must warn again immediately."""
    locks = {"sessions": {}}
    t0 = datetime.datetime(2026, 8, 29, 10, 0, 0)
    h._throttle_warnings("batch", ["[batch] warning A"], locks, t0)
    t1 = t0 + datetime.timedelta(minutes=5)
    h._throttle_warnings("batch", [], locks, t1)  # condition resolved
    assert locks["warned"]["batch"] == {}

    t2 = t1 + datetime.timedelta(minutes=5)
    due = h._throttle_warnings("batch", ["[batch] warning A"], locks, t2)
    assert due == ["[batch] warning A"]  # reappears -> no inherited cooldown


def test_throttle_warnings_categories_are_independent():
    locks = {"sessions": {}}
    now = datetime.datetime(2026, 8, 29, 10, 0, 0)
    h._throttle_warnings("batch", ["same text"], locks, now)
    due = h._throttle_warnings("zone", ["same text"], locks, now)
    assert due == ["same text"]


def _run_stop_capture_err(monkeypatch, capsys, session_id="S1"):
    """Like _run_stop, but returns stderr instead of leaving it drained without
    being read (capsys.readouterr() empties out AND err in a single call)."""
    payload = {"hook_event_name": "Stop", "session_id": session_id}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    h.main()
    return capsys.readouterr().err


def test_stop_hook_does_not_renag_same_batch_warning_next_turn(repo, monkeypatch, capsys):
    """check_batches() fires every turn as long as a task stays uncategorized
    in CLAUDE_BATCH.md: without throttling, the same stderr warning
    would be re-printed on EVERY Stop turn (context cost proportional
    to the number of turns, not to the reality of the backlog)."""
    root, dirs, ctx = repo
    (dirs["TODO"] / "orphan.md").write_text("# orphan\n", encoding="utf-8")

    first_err = _run_stop_capture_err(monkeypatch, capsys)
    assert "orphan.md" in first_err

    second_err = _run_stop_capture_err(monkeypatch, capsys)
    assert "orphan.md" not in second_err


def test_check_batches_ignores_md_refs_outside_list_lines(repo):
    """`.md` refs in header prose (`CLAUDE.md`) or in the Zone line are
    not tasks: only the list lines count."""
    root, dirs, ctx = repo
    (dirs["TODO"] / "real-task.md").write_text("# t\n", encoding="utf-8")
    h.BATCH_FILE.write_text(
        "# Batching\n\nSee § Batching in `crew/CLAUDE_CONTEXT/CYCLE_DE_VIE.md`.\n\n"
        "## Batch A\n\nZone : `src/`, `README.md`\n\n- `real-task.md`\n",
        encoding="utf-8",
    )
    assert h.check_batches() == []


def test_check_batches_still_flags_vanished_and_uncategorized_tasks(repo):
    root, dirs, ctx = repo
    (dirs["TODO"] / "orphan.md").write_text("# o\n", encoding="utf-8")
    h.BATCH_FILE.write_text(
        "## Batch A\n\nZone : `src/`\n\n- `vanished.md`\n", encoding="utf-8"
    )
    warnings = h.check_batches()
    assert any("does not exist" in w and "vanished.md" in w for w in warnings)
    assert any("not categorized" in w and "orphan.md" in w for w in warnings)


def test_prune_closed_batches_removes_fully_closed_section():
    text = (
        "# Batching\n\n"
        "## A classer\n\nplaceholder\n\n"
        "## Batch A\n\nZone : `files/modules`\n\n- `<slug>.md`\n\n"
        "## Batch demo\n\nZone : `src/`\n\n"
        "1. ~~`task-one.md`~~ - done. See `HISTORIQUE.md`.\n"
        "2. ~~`task-two.md`~~ - also done.\n\n"
    )
    new_text, removed = h.prune_closed_batches(text)
    assert removed == ["Batch demo"]
    assert "Batch demo" not in new_text
    assert "task-one.md" not in new_text
    # Unaffected sections intact
    assert "## Batch A" in new_text
    assert "<slug>.md" in new_text
    assert "## A classer" in new_text


def test_prune_closed_batches_keeps_placeholder_batch_untouched():
    """A batch never filled in (0 real task) is not 'closed': nothing to remove."""
    text = "## Batch A\n\nZone : `files/modules`\n\n- `<slug>.md`\n\n"
    new_text, removed = h.prune_closed_batches(text)
    assert removed == []
    assert new_text == text


def test_prune_closed_batches_keeps_partially_closed_batch():
    text = (
        "## Batch open\n\nZone : `other/`\n\n"
        "1. ~~`closed-one.md`~~ - closed.\n"
        "2. `still-open.md` - not finished.\n\n"
    )
    new_text, removed = h.prune_closed_batches(text)
    assert removed == []
    assert new_text == text


def test_prune_closed_batches_ignores_incidental_md_refs_in_zone_and_prose():
    """`*.md` refs in the Zone line (e.g. README.md, CHANGELOG.md) or in
    prose (e.g. 'see HISTORIQUE.md') must not be counted as
    open tasks — only the leading list lines (`- `/`N. `) count."""
    text = (
        "## Batch pkg\n\n"
        "Zone : `README.md`, `CHANGELOG.md`, `scripts/`\n\n"
        "1. ~~`only-task.md`~~ - done, see `HISTORIQUE.md` for details.\n\n"
    )
    new_text, removed = h.prune_closed_batches(text)
    assert removed == ["Batch pkg"]
    assert new_text.strip() == ""


def _write_transcript(tmp_path, usages, model=None):
    """Writes a minimal JSONL transcript: one assistant message per given
    usage (in order), interleaved with non-assistant/empty/corrupted lines
    to check that only the LAST valid assistant entry is kept."""
    path = tmp_path / "transcript.jsonl"
    lines = []
    for u in usages:
        lines.append('{"message": {"role": "user", "content": "hi"}}')
        lines.append("")  # empty line, must be ignored
        lines.append("not json")  # corrupted line, must be ignored
        msg = {"role": "assistant", "usage": u}
        if model:
            msg["model"] = model
        lines.append(json.dumps({"message": msg}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def test_check_context_budget_no_transcript_path_returns_empty():
    assert h.check_context_budget({}) == []


def test_check_context_budget_missing_file_returns_empty(tmp_path):
    missing = str(tmp_path / "does-not-exist.jsonl")
    assert h.check_context_budget({"transcript_path": missing}) == []


def test_check_context_budget_under_threshold_no_warning(tmp_path):
    transcript = _write_transcript(tmp_path, [{"input_tokens": 1000, "cache_read_input_tokens": 2000}])
    assert h.check_context_budget({"transcript_path": transcript}) == []


def test_check_context_budget_over_threshold_warns(tmp_path):
    transcript = _write_transcript(tmp_path, [{
        "input_tokens": 100_000,
        "cache_read_input_tokens": 40_000,
        "cache_creation_input_tokens": 20_000,
    }])
    warnings = h.check_context_budget({"transcript_path": transcript})
    assert len(warnings) == 1
    assert "160" in warnings[0].replace(",", "").replace(" ", "")
    assert "context" in warnings[0]


def test_check_context_budget_uses_last_assistant_usage_not_first(tmp_path):
    """Context grows turn after turn: only the last value counts,
    even if a previous turn already exceeded the threshold and then /clear happened."""
    transcript = _write_transcript(tmp_path, [
        {"input_tokens": 200_000},
        {"input_tokens": 1000},
    ])
    assert h.check_context_budget({"transcript_path": transcript}) == []


def _ctx(tokens):
    return {"input_tokens": tokens}


def test_check_context_budget_200k_window_alerts_at_160k(tmp_path):
    transcript = _write_transcript(tmp_path, [_ctx(160_000)], model="claude-sonnet-5-5")
    assert len(h.check_context_budget({"transcript_path": transcript})) == 1


def test_check_context_budget_same_threshold_for_1m_model(tmp_path):
    """Single 150k threshold, including the [1m] model or total > 210k."""
    model = "claude-opus-5-5[1m]"
    low = _write_transcript(tmp_path, [_ctx(140_000)], model=model)
    assert h.check_context_budget({"transcript_path": low}) == []
    high = _write_transcript(tmp_path, [_ctx(160_000)], model=model)
    assert len(h.check_context_budget({"transcript_path": high})) == 1
    big = _write_transcript(tmp_path, [_ctx(300_000)], model="claude-sonnet-5-5")
    assert len(h.check_context_budget({"transcript_path": big})) == 1


def test_check_context_budget_repeats_only_every_50k_per_session(tmp_path):
    state = {}
    payload = lambda t, sid="S1": {"transcript_path": _write_transcript(
        tmp_path, [_ctx(t)], model="claude-opus-5-5[1m]"), "session_id": sid}
    assert len(h.check_context_budget(payload(160_000), state)) == 1
    assert h.check_context_budget(payload(180_000), state) == []  # < +50k
    assert len(h.check_context_budget(payload(215_000), state)) == 1  # +50k step
    # another session: independent state
    assert len(h.check_context_budget(payload(180_000, "S2"), state)) == 1


def test_check_context_budget_state_resets_when_back_under_threshold(tmp_path):
    state = {}
    p = lambda t: {"transcript_path": _write_transcript(tmp_path, [_ctx(t)]), "session_id": "S1"}
    assert len(h.check_context_budget(p(160_000), state)) == 1
    assert h.check_context_budget(p(20_000), state) == []  # /clear or compaction
    assert len(h.check_context_budget(p(160_000), state)) == 1  # alerts again


def test_stop_context_alert_goes_to_system_message_not_stderr(repo, monkeypatch, capsys, tmp_path):
    transcript = _write_transcript(tmp_path, [_ctx(160_000)])
    payload = {"hook_event_name": "Stop", "session_id": "S1", "transcript_path": transcript}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    h.main()
    cap = capsys.readouterr()
    assert "[context]" not in cap.err
    out = json.loads(cap.out.strip())
    assert "[context]" in out["systemMessage"]
    assert "decision" not in out

    # 2nd Stop, same level: no new alert (50k step per session)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    h.main()
    assert "systemMessage" not in capsys.readouterr().out


def test_stop_context_state_keeps_concurrent_session_entry(repo, monkeypatch, capsys, tmp_path):
    """Another Stop wrote warned.context['S2'] in the meantime: S1's save does not overwrite it."""
    locks = h.load_locks()
    locks.setdefault("warned", {})["context"] = {"S2": 900_000}
    h.save_locks(locks)
    transcript = _write_transcript(tmp_path, [_ctx(160_000)])
    payload = {"hook_event_name": "Stop", "session_id": "S1", "transcript_path": transcript}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    h.main()
    ctx = h.load_locks()["warned"]["context"]
    assert ctx == {"S2": 900_000, "S1": 160_000}


def test_session_end_purges_context_state_without_alert(repo, monkeypatch, capsys, tmp_path):
    transcript = _write_transcript(tmp_path, [_ctx(160_000)])
    stop = {"hook_event_name": "Stop", "session_id": "S1", "transcript_path": transcript}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(stop)))
    h.main()
    capsys.readouterr()
    end = dict(stop, hook_event_name="SessionEnd")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(end)))
    h.main()
    assert "systemMessage" not in capsys.readouterr().out
    assert "S1" not in h.load_locks()["warned"]["context"]


def _run_stop(monkeypatch, capsys, session_id="S1", event="Stop"):
    """Invokes h.main() like the real Stop hook: stdin = JSON payload,
    stdout captured (possible decision JSON if the turn is blocked).
    No transcript_path -> check_context_budget no-op."""
    payload = {"hook_event_name": event, "session_id": session_id}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    h.main()
    out = capsys.readouterr().out.strip()
    return json.loads(out) if out else None


def test_pause_move_not_reported_finished_keeps_lock(repo, monkeypatch, capsys):
    """CURRENT_TASKS -> PAUSED is not a closure: no 'finished' in the
    changelog, no purge of the live lock (see task
    add-paused-lifecycle-state, code review)."""
    root, dirs, ctx = repo
    slug = "my-task.md"
    _write_single_task_batch(dirs, slugs=(slug,))
    (dirs["TODO"] / slug).unlink()
    (dirs["CURRENT_TASKS"] / slug).write_text(f"# {slug}\n", encoding="utf-8")

    sections = h.load_sections()
    locks = h.load_locks()
    h._register_task_lock(slug, "S1", locks, datetime.datetime.now(), sections)
    h.save_locks(locks)

    _run_stop(monkeypatch, capsys)  # establishes the reference snapshot (empty prev)

    (dirs["CURRENT_TASKS"] / slug).replace(dirs["PAUSED"] / slug)  # simulates the pause git mv

    _run_stop(monkeypatch, capsys)

    changelog = (ctx / "CHANGELOG_TACHES.md").read_text(encoding="utf-8")
    assert f"**paused**: `{slug}`" in changelog
    assert "**finished**" not in changelog
    assert slug in h.load_locks()["sessions"]["S1"]["tasks"]


def test_resumed_task_relabeled_and_rechecked_for_batch_collision(repo, monkeypatch, capsys):
    """PAUSED -> CURRENT_TASKS is a resume ('resumed (post-pause)'), not
    a first start, AND must go through check_batch_collisions again like
    a real start. Before the fix (code review): `started` was mutated to
    exclude resumed tasks, hence never revalidated -> this test would wrongly block
    on unfixed code (no collision detected) and confirms the
    fix (collision properly detected)."""
    root, dirs, ctx = repo
    slug_a, slug_b = "task-a.md", "task-b.md"
    _write_single_task_batch(dirs, slugs=(slug_a, slug_b))
    (dirs["TODO"] / slug_a).unlink()
    (dirs["PAUSED"] / slug_a).write_text(f"# {slug_a}\n", encoding="utf-8")
    (dirs["CURRENT_TASKS"] / slug_b).write_text(f"# {slug_b}\n", encoding="utf-8")

    sections = h.load_sections()
    locks = h.load_locks()
    h._register_task_lock(slug_a, "S1", locks, datetime.datetime.now(), sections)
    h._register_task_lock(slug_b, "OTHER", locks, datetime.datetime.now(), sections)
    h.save_locks(locks)

    _run_stop(monkeypatch, capsys, session_id="S1")  # baseline: task-a in PAUSED, task-b in CURRENT_TASKS

    (dirs["PAUSED"] / slug_a).replace(dirs["CURRENT_TASKS"] / slug_a)  # post-pause resume

    decision = _run_stop(monkeypatch, capsys, session_id="S1")

    changelog = (ctx / "CHANGELOG_TACHES.md").read_text(encoding="utf-8")
    assert f"**resumed (post-pause)**: `{slug_a}`" in changelog
    assert f"**started**: `{slug_a}`" not in changelog

    assert decision is not None
    assert decision["decision"] == "block"
    assert "collision" in decision["reason"].lower()


def test_dup_paused_and_current_tasks_blocks(repo, monkeypatch, capsys):
    """Reuses the existing invariant (never two folders at once) for
    PAUSED: a slug present in both PAUSED/ and CURRENT_TASKS/ must
    block the turn."""
    root, dirs, ctx = repo
    slug = "my-task.md"
    (dirs["CURRENT_TASKS"] / slug).write_text(f"# {slug}\n", encoding="utf-8")
    (dirs["PAUSED"] / slug).write_text(f"# {slug}\n", encoding="utf-8")

    decision = _run_stop(monkeypatch, capsys)

    assert decision is not None
    assert decision["decision"] == "block"
    assert "PAUSED" in decision["reason"]


def test_rotate_historique_entries_moves_old_entries_keeps_recent():
    cutoff = datetime.date(2026, 3, 1)
    text = (
        "# History of finished tasks\n\n"
        "Intro.\n\n"
        "## old-task — 2025-01-10\n"
        "What: ancienne.\n\n"
        "## recent-task — 2026-08-20\n"
        "What: recente.\n\n"
    )
    kept, archived, slugs = h.rotate_historique_entries(text, cutoff)
    assert slugs == ["old-task"]
    assert "old-task" not in kept
    assert "recent-task" in kept
    assert "Intro." in kept  # preamble never archived
    assert "old-task" in archived
    assert "recent-task" not in archived


def test_rotate_historique_entries_ignores_undated_entries():
    """Header with no parseable date (malformed entry): never rotated
    blindly, since it cannot be compared to the cutoff."""
    cutoff = datetime.date(2026, 3, 1)
    text = "# Historique\n\n## verif-fork-throwaway\nWhat: no date.\n\n"
    kept, archived, slugs = h.rotate_historique_entries(text, cutoff)
    assert slugs == []
    assert kept == text
    assert archived == ""


def test_rotate_historique_entries_ignores_entries_inside_html_comment():
    """The format example documented in an HTML comment (see real HISTORIQUE.md:
    block <!-- Example: ## <slug> — YYYY-MM-DD ... -->) must
    never be mistaken for a real entry to archive."""
    cutoff = datetime.date(2026, 3, 1)
    text = (
        "# Historique\n\n"
        "<!-- Example:\n"
        "## <task slug> — YYYY-MM-DD\n"
        "What: ...\n"
        "-->\n\n"
        "## real-entry — 2025-01-10\n"
        "What: reelle.\n\n"
    )
    kept, archived, slugs = h.rotate_historique_entries(text, cutoff)
    assert slugs == ["real-entry"]
    assert "<!-- Example:" in kept  # the comment stays in the live file
    assert "<task slug>" in kept
    assert "real-entry" not in kept
    assert "real-entry" in archived


def test_rotate_historique_entries_no_op_when_nothing_old():
    cutoff = datetime.date(2020, 1, 1)
    text = "# Historique\n\n## recent-task — 2026-08-20\nWhat: recente.\n\n"
    kept, archived, slugs = h.rotate_historique_entries(text, cutoff)
    assert slugs == []
    assert kept == text
    assert archived == ""


@pytest.mark.parametrize("rest, slug, date", [
    ("my-task — 2026-12-30", "my-task", "2026-12-30"),
    ("2026-12-30 — my-task (batch « x »)", "my-task", "2026-12-30"),
    ("`my-task.md` (second part) — 2026-12-30 (evening)", "my-task", "2026-12-30"),
    ("2026-12-30 — **my-task** — follows 2025-01-01", "my-task", "2026-12-30"),
    ("**2026-12-30** — `my-task.md`", "my-task", "2026-12-30"),
    ("2026-12-30: my-task", "my-task", "2026-12-30"),
    ("2026-12-30 — 3f-cleanup", "3f-cleanup", "2026-12-30"),
    ("2026-12-30-my-task — 2026-12-31", "2026-12-30-my-task", "2026-12-31"),
    ("my-task — 20/12", "my-task", None),
    ("20/12 — my-task", "my-task", None),
    ("20/12/2026 — my-task", "my-task", None),
    ("2026-02-30 — my-task", "my-task", None),
    ("my-task", "my-task", None),
    ("2026-12-30 — my-task: did x", "my-task", "2026-12-30"),
    ("`my-task.md`: did x — 2026-12-30", "my-task", "2026-12-30"),
    ("2026-12-30 (evening, late) — my-task (batch « x »)", "my-task", "2026-12-30"),
    ("2026-12-30 14:30 — my-task", "my-task", "2026-12-30"),
    ("2026-12-30 14h30 — my-task", "my-task", "2026-12-30"),
    ("2026-12-30 14h, (evening): my-task", "my-task", "2026-12-30"),
    ("2026-12-30T10:00 — my-task", "my-task", None),
    ("2026-12-30T10:00:00.5+01:00 — my-task", "my-task", None),
    ("1.10.11 — 2026-12-30", "1.10.11", "2026-12-30"),
    ("2026-12-30 — 1.10.11", "1.10.11", "2026-12-30"),
    ("2026.1.15 — 2026-12-30", "2026.1.15", "2026-12-30"),
    ("24h — 2026-12-30", "24h", "2026-12-30"),
    ("2026-12-30 — 24h", "24h", "2026-12-30"),
    ("`.env-fix`. — 2026-12-30", ".env-fix", "2026-12-30"),
    ("2026/12/30 — my-task", "my-task", None),
    ("30.12.2026 — my-task", "my-task", None),
    ("30-12-2026 — my-task", "my-task", None),
    ("_2026-12-30_ — _my-task", "_my-task", "2026-12-30"),
    ("2026-12-30 (evening)", "", "2026-12-30"),
    ("2026-12-30", "", "2026-12-30"),
    ("2026-12-30 —", "", "2026-12-30"),
    ("20/12", "", None),
    ("  ", "", None),
])
def test_history_heading_reads_both_orders(rest, slug, date):
    assert h.history_heading(rest) == (slug, date and datetime.date.fromisoformat(date))


def test_history_entries_keep_the_positions_of_the_text():
    text = "# H\n<!-- é\n## old — 2026-01-01\n-->\n## a — 2026-01-02 <!-- x -->\nbody <!-- y --> end\n## 2026-01-03\n"
    first, second = h.history_entries(text)
    assert (first.slug, first.date, first.heading) == ("a", datetime.date(2026, 1, 2), "a — 2026-01-02")
    assert first.body.split() == ["body", "end"]
    assert text[first.start:first.end] == "## a — 2026-01-02 <!-- x -->\nbody <!-- y --> end\n"
    assert (second.slug, second.heading, text[second.start:second.end]) == ("", "2026-01-03", "## 2026-01-03\n")
    assert list(h.history_entries("# H\nno entry\n")) == []


def test_history_slugs_reads_date_first_headings(repo):
    root, dirs, ctx = repo
    (ctx / "HISTORIQUE.md").write_text(
        "# H\n\n<!--\n## 2026-01-01 — commented\n-->\n## 2026-12-30 — new-task (batch « x »)\nWhat: x\n\n"
        "## old-task — 2026-12-01\nWhat: x\n\n## 2026-11-30\nWhat: a day without a task.\n\n##  \n", encoding="utf-8")
    assert h._history_slugs() == {"new-task.md", "old-task.md"}


def test_rotate_historique_entries_archives_date_first_entries():
    text = ("# H\n\n## 2026-08-20 — recent-task (batch « x »)\nWhat: x.\n\n## 2025-01-10 — old-task (batch « y »)\nWhat: y.\n\n"
            "## 2025-01-09\nWhat: a day without a task.\n\n## 20/12 — no-year\nWhat: z.\n\n")
    kept, archived, slugs = h.rotate_historique_entries(text, datetime.date(2026, 3, 1))
    assert slugs == ["old-task", "2025-01-09"], "an entry without a task is named by its heading"
    assert "recent-task" in kept and "no-year" in kept and "old-task" not in kept
    assert archived.startswith("## 2025-01-10 — old-task (batch « y »)\n"), "the heading is never rewritten"


def test_rotate_historique_writes_archive_and_trims_live_file(repo, monkeypatch):
    root, dirs, ctx = repo
    histo = ctx / "HISTORIQUE.md"
    histo.write_text(
        "# History of finished tasks\n\nIntro.\n\n"
        "## old-task — 2025-01-10\nWhat: ancienne.\n\n"
        "## recent-task — 2026-08-20\nWhat: recente.\n\n",
        encoding="utf-8",
    )
    archive = ctx / "HISTORIQUE_ARCHIVE.md"

    rotated = h.rotate_historique(datetime.datetime(2026, 8, 29))

    assert rotated == ["old-task"]
    live = histo.read_text(encoding="utf-8")
    assert "old-task" not in live
    assert "recent-task" in live
    assert archive.exists()
    assert "old-task" in archive.read_text(encoding="utf-8")


def _seed_session_lock(root, slug, session_id="S1"):
    since = (datetime.datetime.now() - datetime.timedelta(minutes=5)).isoformat()
    h.save_locks({"sessions": {session_id: {
        "batch": "Batch Zone1", "tasks": [slug],
        "worktree": f"../{root.name}-batch-zone1", "branch": "crew/batch-zone1", "since": since,
    }}})


def test_stop_purges_lock_of_task_closed_in_worktree(repo, monkeypatch, capsys):
    """Task started AND closed in a worktree: the main checkout never
    saw it in CURRENT_TASKS/, so never in `finished` -> the lock
    stayed forever (ghost session in crew_lock.json). A task
    absent from the main checkout AND the session's worktree is closed."""
    root, dirs, ctx = repo
    slug = "closed-in-worktree.md"
    _seed_session_lock(root, slug)

    _run_stop(monkeypatch, capsys, session_id="OTHER")

    assert "S1" not in h.load_locks()["sessions"]


def test_stop_keeps_lock_of_task_current_in_session_worktree(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    slug = "in-progress-worktree.md"
    wt_current = root.parent / f"{root.name}-batch-zone1" / "crew" / "CURRENT_TASKS"
    wt_current.mkdir(parents=True)
    (wt_current / slug).write_text(f"# {slug}\n", encoding="utf-8")
    _seed_session_lock(root, slug)

    _run_stop(monkeypatch, capsys, session_id="OTHER")

    assert h.load_locks()["sessions"]["S1"]["tasks"] == [slug]


def test_stop_keeps_lock_of_task_still_in_main_todo(repo, monkeypatch, capsys):
    """Worktree not merged yet: the task is still in TODO/ of the main
    checkout -> still alive, lock kept."""
    root, dirs, ctx = repo
    slug = "not-yet-merged.md"
    (dirs["TODO"] / slug).write_text(f"# {slug}\n", encoding="utf-8")
    _seed_session_lock(root, slug)

    _run_stop(monkeypatch, capsys, session_id="OTHER")

    assert h.load_locks()["sessions"]["S1"]["tasks"] == [slug]


def test_purge_closed_task_locks_skipped_outside_main_checkout(repo, monkeypatch):
    """From a worktree (`.git` = file), ROOT does not see the crew state of the
    main checkout: purge nothing rather than release a real lock."""
    root, dirs, ctx = repo
    worktree_root = root.parent / f"{root.name}-wt"
    (worktree_root / "crew" / "TODO").mkdir(parents=True)
    (worktree_root / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    monkeypatch.setattr(h, "ROOT", worktree_root)
    locks = {"sessions": {"S1": {"tasks": ["unknown.md"], "worktree": None}}}

    assert h.purge_closed_task_locks(locks) == []
    assert locks["sessions"]["S1"]["tasks"] == ["unknown.md"]


def _write_two_overlapping_batches(slug_a="task-a.md", slug_b="task-b.md"):
    """Two batches whose `Zone :` entries overlap (`shared/` vs `shared/x.py`).
    Creates no task file: each test places a and b where it wants."""
    h.BATCH_FILE.write_text(
        "# Batching\n\n"
        f"## Batch A · ⏳ not started\n\nZone : `shared/`\n\n- `{slug_a}`\n\n"
        f"## Batch B · ⏳ not started\n\nZone : `shared/x.py`\n\n- `{slug_b}`\n",
        encoding="utf-8",
    )


def _lock_sessions(root, by_session):
    """crew_lock.json with one live session per entry {session_id: [slugs]}."""
    since = (datetime.datetime.now() - datetime.timedelta(minutes=5)).isoformat()
    h.save_locks({"sessions": {
        sid: {"batch": None, "tasks": list(tasks), "worktree": f"../{root.name}-batch-{sid.lower()}",
              "branch": f"crew/batch-{sid.lower()}", "since": since}
        for sid, tasks in by_session.items()
    }})


def test_zone_overlap_ignores_batches_with_only_todo_tasks(repo, monkeypatch, capsys):
    """False positive observed (voyageo/time2cook): two 'not started' batches
    whose tasks are all in TODO/ were treated as active ->
    a `[zone]` warning every turn. Active = >=1 task in
    CURRENT_TASKS/PAUSED or held by a lock (crew/CLAUDE_CONTEXT/CYCLE_DE_VIE.md § Batching)."""
    root, dirs, ctx = repo
    _write_two_overlapping_batches()
    for s in ("task-a.md", "task-b.md"):
        (dirs["TODO"] / s).write_text(f"# {s}\n", encoding="utf-8")

    err = _run_stop_capture_err(monkeypatch, capsys)

    assert "[zone]" not in err


def test_zone_overlap_warns_when_both_batches_in_progress(repo, monkeypatch, capsys):
    """Safeguard kept: one batch in CURRENT_TASKS and the other in PAUSED
    (pause = still active) overlapping -> warning."""
    root, dirs, ctx = repo
    _write_two_overlapping_batches()
    (dirs["CURRENT_TASKS"] / "task-a.md").write_text("# a\n", encoding="utf-8")
    (dirs["PAUSED"] / "task-b.md").write_text("# b\n", encoding="utf-8")

    err = _run_stop_capture_err(monkeypatch, capsys)

    assert "[zone]" in err


def test_zone_overlap_counts_task_locked_from_worktree(repo, monkeypatch, capsys):
    """Task started in a batch worktree: still in TODO/ in the main
    checkout, but held by a live lock -> its batch is active."""
    root, dirs, ctx = repo
    _write_two_overlapping_batches()
    (dirs["TODO"] / "task-a.md").write_text("# a\n", encoding="utf-8")
    (dirs["CURRENT_TASKS"] / "task-b.md").write_text("# b\n", encoding="utf-8")
    _lock_sessions(root, {"WT": ["task-a.md"]})

    # S1 (the turn's session) takes over task-b via the `started` fallback:
    # cross-session overlap -> blocking (stdout) rather than a warning.
    decision = _run_stop(monkeypatch, capsys, session_id="S1")

    assert decision and decision.get("decision") == "block", decision
    assert "zone" in decision["reason"]


def test_zone_overlap_does_not_block_uninvolved_third_session(repo, monkeypatch, capsys):
    """Two colliding batches locked by S1 and S2: a 3rd session S3,
    foreign to both, must not be blocked (it can do nothing about it;
    blocking it loops Stop->reinvoke). Warning only."""
    root, dirs, ctx = repo
    _write_two_overlapping_batches()
    for s in ("task-a.md", "task-b.md"):
        (dirs["TODO"] / s).write_text(f"# {s}\n", encoding="utf-8")
    _lock_sessions(root, {"S1": ["task-a.md"], "S2": ["task-b.md"]})

    decision = _run_stop(monkeypatch, capsys, session_id="S3")

    assert decision is None or decision.get("decision") != "block", decision


def test_zone_overlap_blocks_involved_session(repo, monkeypatch, capsys):
    """Same collision, seen by S1 (involved): blocking kept."""
    root, dirs, ctx = repo
    _write_two_overlapping_batches()
    for s in ("task-a.md", "task-b.md"):
        (dirs["TODO"] / s).write_text(f"# {s}\n", encoding="utf-8")
    _lock_sessions(root, {"S1": ["task-a.md"], "S2": ["task-b.md"]})

    decision = _run_stop(monkeypatch, capsys, session_id="S1")

    assert decision and decision.get("decision") == "block", decision


def test_in_progress_task_slugs_ignores_expired_session_lock(repo):
    """A dead session (since > LOCK_TTL, not purged yet: dashboard or
    non-Stop read) must not make its batch active."""
    root, dirs, ctx = repo
    old = (datetime.datetime.now() - h.LOCK_TTL - datetime.timedelta(minutes=1)).isoformat()
    fresh = (datetime.datetime.now() - datetime.timedelta(minutes=5)).isoformat()
    locks = {"sessions": {
        "DEAD": {"tasks": ["dead.md"], "since": old},
        "LIVE": {"tasks": ["alive.md"], "since": fresh},
    }}

    assert h.in_progress_task_slugs(locks) == {"alive.md"}


def test_check_zone_overlaps_observer_view_blocks_cross_session(repo):
    """observer=True (dashboard): observer view, any
    cross-session conflict is still reported as blocking."""
    root, dirs, ctx = repo
    _write_two_overlapping_batches()
    _lock_sessions(root, {"S1": ["task-a.md"], "S2": ["task-b.md"]})
    locks = h.load_locks()

    warnings, blocking = h.check_zone_overlaps(
        h.load_sections(), h.in_progress_task_slugs(locks), locks, observer=True)

    assert blocking and not warnings


# --- Lock shared between the main checkout and worktrees (task verrou-partage-worktrees) ---

def _fake_main(tmp_path, with_crew=True):
    main = tmp_path / "main"
    (main / ".git").mkdir(parents=True)
    if with_crew:
        (main / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    return main


def _fake_worktree(tmp_path, main, gitdir_text=None, commondir="../.."):
    wt = tmp_path / "wt"
    wt.mkdir()
    gitdir = main / ".git" / "worktrees" / "wt"
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text(commondir + "\n", encoding="utf-8")
    (wt / ".git").write_text(f"gitdir: {gitdir_text or gitdir}\n", encoding="utf-8")
    return wt


def test_main_root_from_worktree_git_file(tmp_path):
    main = _fake_main(tmp_path)
    wt = _fake_worktree(tmp_path, main)
    assert h._resolve_main_root(wt) == main.resolve()


def test_main_root_is_root_when_git_is_dir(tmp_path):
    main = _fake_main(tmp_path)
    assert h._resolve_main_root(main) == main


def test_main_root_relative_gitdir_and_backslashes(tmp_path):
    main = _fake_main(tmp_path)
    wt = _fake_worktree(tmp_path, main, gitdir_text=r"..\main\.git\worktrees\wt", commondir=r"..\..")
    assert h._resolve_main_root(wt) == main.resolve()


def test_main_root_fallback_no_git(tmp_path):
    assert h._resolve_main_root(tmp_path) == tmp_path


def test_main_root_fallback_bare_repo(tmp_path):
    bare = tmp_path / "bare.git"
    (bare / "worktrees" / "wt").mkdir(parents=True)
    (bare / "worktrees" / "wt" / "commondir").write_text("../..\n", encoding="utf-8")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {bare / 'worktrees' / 'wt'}\n", encoding="utf-8")
    assert h._resolve_main_root(wt) == wt


def test_main_root_fallback_main_without_crew(tmp_path):
    main = _fake_main(tmp_path, with_crew=False)
    wt = _fake_worktree(tmp_path, main)
    assert h._resolve_main_root(wt) == wt


def test_main_root_fallback_unreadable_git_file(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("garbage\n", encoding="utf-8")
    assert h._resolve_main_root(wt) == wt


def _as_checkout(monkeypatch, root, main):
    """Points the module at `root` (main checkout or worktree) as
    if the hook were running there: local ROOT/CTX/BATCH_FILE, shared lock."""
    monkeypatch.setattr(h, "ROOT", root)
    monkeypatch.setattr(h, "MAIN_ROOT", main)
    monkeypatch.setattr(h, "DIRS", {name: root / "crew" / name for name in h.DIRS})
    monkeypatch.setattr(h, "CTX", root / "crew" / "CLAUDE_CONTEXT")
    monkeypatch.setattr(h, "BATCH_FILE", root / "crew" / "CLAUDE_BATCH.md")
    _, locks_file, locks_mutex = h._shared_lock_paths(root)
    monkeypatch.setattr(h, "LOCKS_FILE", locks_file)
    monkeypatch.setattr(h, "LOCKS_MUTEX", locks_mutex)


def _two_checkouts(tmp_path):
    main = _fake_main(tmp_path)
    wt = _fake_worktree(tmp_path, main)
    (wt / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    for r in (main, wt):
        (r / "crew" / "CLAUDE_BATCH.md").write_text(
            "# Batching\n\n## Batch Zone1\n\nZone : `zone1/`\n\n- `t.md`\n", encoding="utf-8")
    return main.resolve(), wt


def _seed_lock(session_id, now=None):
    since = (now or datetime.datetime.now() - datetime.timedelta(minutes=5)).isoformat()
    h.save_locks({"sessions": {session_id: {
        "batch": "Batch Zone1", "tasks": ["t.md"],
        "worktree": "../main-batch-zone1", "branch": "crew/batch-zone1", "since": since}}})


def test_worktree_session_writes_main_lock(tmp_path):
    main, wt = _two_checkouts(tmp_path)
    resolved_main, locks_file, mutex = h._shared_lock_paths(wt)
    assert resolved_main == main
    assert locks_file == main / "crew" / "CLAUDE_CONTEXT" / "crew_lock.json"
    assert mutex.parent == locks_file.parent


def test_gate_main_blocks_zone_claimed_from_worktree(tmp_path, monkeypatch):
    main, wt = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, wt, main)
    _seed_lock("WT")
    _as_checkout(monkeypatch, main, main)
    with pytest.raises(SystemExit) as ei:
        h.gate_pretooluse({"tool_name": "Edit", "session_id": "MAIN",
                           "tool_input": {"file_path": str(main / "zone1" / "x.py")}})
    assert ei.value.code == 2


def test_gate_worktree_blocks_zone_claimed_from_main(tmp_path, monkeypatch):
    main, wt = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, main, main)
    _seed_lock("MAIN")
    _as_checkout(monkeypatch, wt, main)
    with pytest.raises(SystemExit) as ei:
        h.gate_pretooluse({"tool_name": "Edit", "session_id": "WT",
                           "tool_input": {"file_path": str(wt / "zone1" / "x.py")}})
    assert ei.value.code == 2


def _gate_blocks(tool, tool_input, session="ME", **payload):
    """True when the gate blocks this call."""
    try:
        h.gate_pretooluse({"tool_name": tool, "session_id": session, "tool_input": tool_input, **payload})
    except SystemExit as e:
        assert e.code == 2
        return True
    return False


def _bash_gate(command, cwd=None, session="ME"):
    return _gate_blocks("Bash", {"command": command}, session, **({"cwd": str(cwd)} if cwd else {}))


@pytest.fixture
def zoned(tmp_path, monkeypatch):
    """Main checkout and worktree; another session holds `zone1/`, `.claude/skills/` and `root.py`."""
    main, wt = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, main, main)
    (main / "crew" / "CLAUDE_BATCH.md").write_text(
        "# Batching\n\n## Batch Zone1\n\nZone : `zone1/`, `.claude/skills/`, `root.py`\n\n- `t.md`\n", encoding="utf-8")
    for folder in ("zone1", "zone2", ".claude/skills"):
        (main / folder).mkdir(parents=True)
    _seed_lock("OTHER")
    return main, wt


def test_gate_checks_the_rest_of_a_command_with_a_resume_marker(zoned):
    main, _ = zoned
    h.DIRS["CURRENT_TASKS"].mkdir()
    _put(h.DIRS, "CURRENT_TASKS", "mine.md")
    assert _bash_gate(': "crew-resume:mine.md" && rm zone1/x.py', main)
    assert h._slug_session_map(h.load_locks()).get("mine.md") == "ME"  # the claim itself is kept
    assert not _bash_gate(': "crew-resume:mine.md"', main)


@pytest.mark.parametrize("path, claimed", [
    ("wt/crew/CURRENT_TASKS/t.md", True),                   # this checkout
    ("wt/crew/PAUSED/t.md", True),
    ("main/crew/CURRENT_TASKS/t.md", True),
    ("main/crew/PAUSED/t.md", True),
    ("main-batch-zone1/crew/CURRENT_TASKS/t.md", True),     # the worktree of its batch
    ("main-batch-zone1/crew/PAUSED/t.md", True),
    ("main/crew/TODO/t.md", False),                         # not started: nothing to resume
    ("main/crew/CURRENT_TASKS/INDEX.md", False),            # generated, not a task
    ("main/crew/CURRENT_TASKS/other.md", False),
])
def test_a_resume_marker_only_claims_a_task_in_progress_or_paused(tmp_path, monkeypatch, path, claimed):
    main, wt = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, wt, main)
    file = tmp_path / path
    file.parent.mkdir(parents=True)
    file.write_text("# T\n", encoding="utf-8")
    slug = "INDEX.md" if file.name == "INDEX.md" else "t.md"
    assert not _bash_gate(f': "crew-resume:{slug}"', wt)
    assert h._slug_session_map(h.load_locks()) == ({slug: "ME"} if claimed else {})


def _task_file(folder, slug="t.md"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / slug).write_text("# T\n", encoding="utf-8")


# Batches of a worktree: ignored by Git, or older than the task, or than the last tasks of its batch
OLD_BATCHES = [None, "# Batching\n", "# Batching\n\n## Batch Zone1\n\nZone : `old/`\n\n- `old.md`\n"]


def _worktree_with_batches(tmp_path, monkeypatch, local):
    main, wt = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, wt, main)
    h.BATCH_FILE.unlink()
    if local:
        h.BATCH_FILE.write_text(local, encoding="utf-8")
    return main, wt


@pytest.mark.parametrize("local", OLD_BATCHES)
def test_a_resume_marker_finds_the_batch_worktree_through_the_main_checkout(tmp_path, monkeypatch, local):
    _, wt = _worktree_with_batches(tmp_path, monkeypatch, local)
    _task_file(tmp_path / "main-batch-zone1" / "crew" / "CURRENT_TASKS")
    assert not _bash_gate(': "crew-resume:t.md"', wt)
    assert h._slug_session_map(h.load_locks()) == {"t.md": "ME"}


def test_a_resume_marker_is_refused_when_another_session_holds_the_task(zoned):
    main, _ = zoned
    h.DIRS["CURRENT_TASKS"].mkdir()
    _put(h.DIRS, "CURRENT_TASKS", "t.md")
    assert _bash_gate(': "crew-resume:t.md"', main)
    assert h._slug_session_map(h.load_locks()) == {"t.md": "OTHER"}


MOVE = _git_mv_command("{0}")


@pytest.mark.parametrize("slug", ["t.md", "closed.md", "ghost.md"])  # listed, closed, in no batch
@pytest.mark.parametrize("command", [
    f"cat > note.md <<'EOF'\n{MOVE}\nEOF",
    f"git commit -m \"$(cat <<'EOF'\nfix: a\n\n{MOVE}\nEOF\n)\"",
    f"ls # {MOVE}",
    f"grep -rn '{MOVE}' docs",
    f"bash tools/note.sh <<'EOF'\n{MOVE}\nEOF",
    f"bash -c 'cat > note.md' <<'EOF'\n{MOVE}\nEOF",
])
def test_a_move_that_is_only_quoted_claims_and_blocks_nothing(tmp_path, monkeypatch, command, slug):
    main, _ = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, main, main)
    h.BATCH_FILE.write_text(h.BATCH_FILE.read_text(encoding="utf-8") + "- ~~`closed.md`~~\n", encoding="utf-8")
    _task_file(h.DIRS["TODO"], slug)
    assert not _bash_gate(command.format(slug), main)
    assert h.load_locks()["sessions"] == {}


@pytest.mark.parametrize("command", [
    MOVE.format("t.md"),
    'cd "$(git rev-parse --show-toplevel)" && git mv -f crew/TODO/t.md crew/CURRENT_TASKS/',
    'git mv "$ROOT/crew/TODO/t.md" "$ROOT/crew/CURRENT_TASKS/t.md"',
    "git mv 'crew\\TODO\\t.md' 'crew\\CURRENT_TASKS\\t.md'",
    "mv a.txt b.txt; " + MOVE.format("t.md"),
    f"cat > a.md <<'EOF'\n{MOVE.format('ghost.md')}\nEOF\n{MOVE.format('t.md')}",
    f"bash <<'EOF'\n{MOVE.format('t.md')}\nEOF",
    f"bash -euo pipefail -s now <<'EOF'\n{MOVE.format('t.md')}\nEOF",
    "echo '# T' > crew/TODO/t.md && " + MOVE.format("t.md"),
    "rtk " + MOVE.format("t.md"),
])
def test_a_move_that_is_run_claims_its_task(tmp_path, monkeypatch, command):
    """Whether its file is there or not: the same command may create it, and it may be in a worktree unknown here."""
    main, _ = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, main, main)
    assert not _bash_gate(command, main)
    assert h._slug_session_map(h.load_locks()) == {"t.md": "ME"}


@pytest.mark.parametrize("folder, claimed", [
    ("main/crew/TODO", True),
    ("wt/crew/TODO", True),                     # this checkout
    ("main-batch-zone1/crew/TODO", True),       # the worktree of its batch
    ("main/crew/PAUSED", False),                # not where the command takes it
    ("main/crew/CURRENT_TASKS", False),         # moved already
])
def test_without_crewlib_a_move_only_claims_a_task_that_is_there(tmp_path, monkeypatch, folder, claimed):
    """The text of a heredoc cannot be told from a command there: the file is the only sign."""
    main, wt = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, wt, main)
    monkeypatch.setattr(h, "_crewlib", lambda name: None)
    _task_file(tmp_path / folder)
    assert not _bash_gate(MOVE.format("t.md"), wt)
    assert h._slug_session_map(h.load_locks()) == ({"t.md": "ME"} if claimed else {})


@pytest.mark.parametrize("command", [MOVE.format("ghost.md"), "for t in a b; do git mv crew/TODO/$t.md crew/CURRENT_TASKS/$t.md; done"])
def test_a_move_of_a_task_in_no_batch_is_still_blocked(tmp_path, monkeypatch, command):
    main, _ = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, main, main)
    assert _bash_gate(command, main)


@pytest.mark.parametrize("local", OLD_BATCHES)
def test_a_worktree_guards_the_zones_known_to_the_main_checkout(tmp_path, monkeypatch, local):
    main, wt = _worktree_with_batches(tmp_path, monkeypatch, local)
    _seed_lock("OTHER")

    def edit_blocked(root, session="ME"):
        return _gate_blocks("Edit", {"file_path": str(root / "zone1" / "x.py")}, session)
    assert [edit_blocked(root) for root in (main, wt, tmp_path / "main-batch-zone1")] == [True] * 3
    assert _bash_gate("rm zone1/x.py", wt)
    assert not edit_blocked(wt, "OTHER") and not _bash_gate("rm zone2/x.py", wt)


@pytest.mark.parametrize("local", OLD_BATCHES)
@pytest.mark.parametrize("command, folder", [(MOVE.format("t.md"), "TODO"), (': "crew-resume:t.md"', "CURRENT_TASKS")])
def test_a_claim_in_a_worktree_knows_its_batch(tmp_path, monkeypatch, local, command, folder):
    _, wt = _worktree_with_batches(tmp_path, monkeypatch, local)
    _task_file(h.DIRS[folder])
    assert not _bash_gate(command, wt)
    lock = h.load_locks()["sessions"]["ME"]
    assert (lock["batch"], lock["worktree"], lock["branch"]) == ("Batch Zone1", "../main-batch-zone1", "crew/batch-zone1")
    from crewlib import events, store
    with store.open(events.tables) as st:
        assert st.read("SELECT task, batch FROM task_event") == [("t", "Batch Zone1")]


@pytest.mark.parametrize("local", OLD_BATCHES)
def test_a_move_in_a_worktree_sees_the_neighbours_known_to_the_main_checkout(tmp_path, monkeypatch, local):
    main, wt = _worktree_with_batches(tmp_path, monkeypatch, local and local + "- `new.md`\n")
    batches = main / "crew" / "CLAUDE_BATCH.md"
    batches.write_text(batches.read_text(encoding="utf-8") + "- `new.md`\n", encoding="utf-8")
    _seed_lock("OTHER")
    assert _bash_gate("echo '# T' > crew/TODO/new.md; " + MOVE.format("new.md"), wt)
    assert h._slug_session_map(h.load_locks()) == {"t.md": "OTHER"}


@pytest.mark.parametrize("command, cwd, blocked", [
    ("rm zone1/x.py", ".", True),
    ("rm ./zone1/x.py", ".", True),
    ("rm zone1/x.py", None, True),                       # no folder in the payload: the project root
    ("rm x.py", "zone1", True),                          # relative to the folder of the command
    ("rm zone1/x.py", "zone2", False),                   # zone2/zone1/x.py
    ("rm ../zone1/x.py", "zone2", True),
    ("rm ../root.py", ".", False),                       # outside the repository
    ("rm .claude/skills/a.md", ".", True),               # the dot of the name is kept
    ("cd zone1 && rm x.py", ".", True),
    ("cd zone2; cd ../zone1; echo a > x.py", ".", True),
    ("(cd zone1 && ls ..); rm x.py", ".", False),        # the subshell gives the folder back
    ('cd "$SOMEWHERE" && rm zone1/x.py', ".", True),     # unknown folder: checked as before
    ("rm a.tmp; python zone1/x.py", ".", False),         # the second command only reads
    ("rm a.tmp\ncat zone1/x.py", ".", False),
    ("rm a.tmp && rm zone1/x.py", ".", True),
    ("rm a.tmp 2>&1 zone1/x.py", ".", True),
    ("cp zone1/x.py zone2/x.py", ".", False),            # a source is only read
    ("cp zone2/x.py zone1/", ".", True),
    ("cp -t zone1 zone2/x.py", ".", True),
    ("mv zone1/x.py zone2/x.py", ".", True),             # a moved file leaves the zone
    ("cp zone1/x.py zone2/x.py 2>/dev/null", ".", False),
    ("cp zone2/x.py zone1/ > log.txt 2>&1", ".", True),
    ("cp --target-directory=zone1 zone2/x.py", ".", True),
    ("cp $(git ls-files zone2) zone1/", ".", True),
    ("rm $(cat list) zone1/x.py", ".", True),
    ("cp zone2/x.py \"$TMP/x.py\"", "zone1", False),
    ("rm a.txt # don't touch\nrm zone1/x.py", ".", True),
    ("bash -c 'echo a > zone1/x.py'", ".", True),
    ("echo a >zone1/x.py", ".", True),
    ("make 2> zone1/log.txt", ".", True),
    # Text is not a command
    ("awk '$3 > 5' data.txt", "zone1", False),
    ("git log --format='%an -> %s'", "zone1", False),
    ('python -c "print(1 if a > b else 2)"', "zone1", False),
    ("echo $((3 > 2)) && ls", "zone1", False),
    ("ls # rm x.py > y.txt", "zone1", False),
    ("cat > zone2/run.sh <<'EOF'\ncd zone1\nrm x.py\nEOF\nrm x.tmp", ".", False),
    ("cat > zone2/a.md <<EOF\nit's\ncd zone2\nEOF\nrm zone1/x.py", ".", True),
    ("cat > zone1/a.md <<-EOF\n\ttext\n\tEOF\nls", ".", True),
    ("git commit -m \"$(cat <<'EOF'\nfix: \"a\" > b\n\ncd zone1; rm x.py (it's old)\nEOF\n)\" && ls", ".", False),
    ("git commit -m \"$(cat <<'EOF'\nit's \"new\nEOF\n)\" && rm zone1/x.py", ".", True),
    ('echo "$(rm zone1/x.py)"', ".", True),
    ("while read f; do echo a; done <<< 'x' > zone1/out.txt", ".", True),
    # A place only the shell knows
    ('grep x y.py > "$TMP/out.txt"', "zone1", False),
    ("grep x y.py > ~/out.txt", "zone1", False),
    ('rm -f "$TMP/out.txt" `cat list`', "zone1", False),
    ('cd "$(git rev-parse --show-toplevel)" && rm zone1/x.py', "zone2", True),
    ("cd zone1 && make && cd - && rm x.py", ".", False),
    ('cd "$(mktemp -d)" && rm -rf zone1', ".", False),
    ("cd ~/other && rm -rf zone1/a", ".", False),
    # `rm` is only a word there
    ("docker rm web", "zone1", False),
    ("git remote rm upstream", "zone1", False),
    ("grep -n rm zone1/x.py", ".", False),
    # The command is not the first word
    ("sudo -u me rm zone1/x.py", ".", True),
    ("A=1 timeout 5 rm zone1/x.py", ".", True),
    ("timeout -s KILL 5 rm zone1/x.py", ".", True),
    ("sudo timeout -s USR1 5 rm zone1/x.py", ".", True),
    ("stdbuf -o L rm zone1/x.py", ".", True),
    ("sudo -s rm zone1/x.py", ".", True),                # not an option with a value there
    ("setsid rm zone1/x.py", ".", True),
    ("git --git-dir .git --work-tree . rm zone1/x.py", ".", True),
    ("ls | xargs -I {} mv {} zone1/", ".", True),
    ("git rm -q zone1/x.py", ".", True),
    ("git -C zone1 rm x.py", ".", True),
    ('git -C "$TMP/clone" rm -r zone1', ".", False),
    ("if true; then rm zone1/x.py; fi", ".", True),
    ("find . -name '*.py' -exec cp {} /tmp/x \\;", "zone1", False),
    ("find zone2 -name '*.py' -exec cp {} zone1/ \\; -print", ".", True),
    ("find zone2 -exec mv -t zone1 {} +", ".", True),
    ("rm $'it\\'s' zone1/x.py; echo 'a'", ".", True),
    ("bash <<'EOF'\nrm zone1/x.py\nEOF", ".", True),
    ("A=1 sudo bash -s <<'EOF'\nrm zone1/x.py\nEOF", ".", True),
    ("bash -eo pipefail <<'EOF'\nrm zone1/x.py\nEOF", ".", True),
    ("bash run.sh <<'EOF'\nrm zone1/x.py\nEOF", ".", False),
    ("bash /dev/stdin <<'EOF'\nrm zone1/x.py\nEOF", ".", True),
    ("bash --rcfile a.sh <<'EOF'\nrm zone1/x.py\nEOF", ".", True),
])
def test_gate_reads_relative_paths_from_the_folder_of_the_command(zoned, command, cwd, blocked):
    main, _ = zoned
    assert _bash_gate(command, cwd and main / cwd) is blocked


def test_gate_reads_a_long_command_quickly(zoned):
    main, _ = zoned
    start = time.monotonic()
    page = "<a href='x'>it</a> rm b > c\n" * 8000
    assert _bash_gate(f"cat > a.html <<'EOF'\n{page}EOF\nrm zone1/x.py", main)
    assert not _bash_gate("eval " * 3000 + "ls; " + "find -exec " * 3000, main)
    assert not _bash_gate("echo " + "1" * 200_000 + "; echo '" + "((\"" * 50_000 + "'", main)
    assert time.monotonic() - start < 5


def test_gate_leaves_another_folder_with_the_same_names_alone(zoned, tmp_path):
    other = tmp_path / "elsewhere"
    (other / "zone1").mkdir(parents=True)
    assert not _bash_gate("rm zone1/x.py", other)
    assert not _bash_gate(f"cd '{other.as_posix()}' && rm zone1/x.py", zoned[0])


def test_gate_follows_a_command_into_the_worktree_of_the_zone(zoned):
    main, wt = zoned
    locks = h.load_locks()
    locks["sessions"]["OTHER"]["worktree"] = f"../{wt.name}"
    h.save_locks(locks)
    assert _bash_gate("rm zone1/x.py", wt)
    assert _bash_gate(f"cd '{wt.as_posix()}' && rm zone1/x.py", main)
    assert not _bash_gate("rm zone1/x.py", wt, session="OTHER")


@pytest.mark.parametrize("command, blocked", [
    ("rm zone1/x.py", True),
    ("rm -rf 'zone1/a b.py'", True),
    ("mv zone1/x.py zone2/x.py", True),
    ("ls && /bin/cp zone2/x.py zone1/", True),
    ("echo a >zone1/x.py", True),
    ("echo a >> zone1/x.py", True),
    ("rm .claude/skills/a.md", True),
    ("rm ./.claude/skills/a.md", True),
    ("cd zone2 && rm ../zone1/x.py", True),              # the folder is not known: `../` is dropped
    ("cd zone2/a && mv ../../zone1/x.py .", True),
    ("cd zone2 && echo a > ../zone1/x.py", True),
    ("rm .//zone1/x.py", True),
    ("cd zone2 && rm ../zone3/x.py", False),
    ("echo it's > zone1/x.py", True),                    # not readable as shell words
    ("rm zone2/x.py", False),
    ("cat zone1/x.py", False),
    ("make > zone2/log.txt 2>&1", False),
])
def test_gate_reads_shell_commands_without_crewlib(zoned, monkeypatch, command, blocked):
    monkeypatch.setattr(h, "_crewlib", lambda name: None)
    assert _bash_gate(command, zoned[0] / "zone2") is blocked  # the folder of the command is not used


@pytest.mark.skipif(os.name != "nt", reason="Git Bash paths")
def test_gate_reads_git_bash_drive_paths(zoned):
    main, _ = zoned
    posix = f"/{main.drive[0].lower()}{main.as_posix()[2:]}"
    assert _bash_gate(f"rm '{posix}/zone1/x.py'", main)
    assert _bash_gate(f"cd '{posix}/zone1' && rm x.py", main)


def test_worktree_paths_use_main_root_name(tmp_path, monkeypatch):
    main, wt = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, wt, main)
    assert h._worktree_paths_for("Batch X") == ("../main-batch-x", "crew/batch-x")


def test_throttle_warned_scoped_per_checkout(tmp_path, monkeypatch):
    main, wt = _two_checkouts(tmp_path)
    locks = {"sessions": {}}
    now = datetime.datetime(2026, 8, 29, 10, 0, 0)
    _as_checkout(monkeypatch, main, main)
    assert h._throttle_warnings("batch", ["same"], locks, now) == ["same"]
    _as_checkout(monkeypatch, wt, main)
    assert h._throttle_warnings("batch", ["same"], locks, now) == ["same"]
    assert h._throttle_warnings("batch", ["same"], locks, now) == []


def test_batch_locks_md_not_written_from_worktree(tmp_path, monkeypatch):
    main, wt = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, wt, main)
    out = wt / "crew" / "CLAUDE_CONTEXT" / "BATCH_LOCKS.md"
    monkeypatch.setattr(h, "BATCH_LOCKS_MD", out)
    h.regen_batch_locks_md([], {"sessions": {}}, set())
    assert not out.exists()
    _as_checkout(monkeypatch, main, main)
    out_main = main / "crew" / "CLAUDE_CONTEXT" / "BATCH_LOCKS.md"
    monkeypatch.setattr(h, "BATCH_LOCKS_MD", out_main)
    h.regen_batch_locks_md([], {"sessions": {}}, set())
    assert out_main.exists()


def test_legacy_worktree_lock_merged_then_removed(tmp_path, monkeypatch):
    main, wt = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, main, main)
    old = (datetime.datetime.now() - datetime.timedelta(minutes=30)).isoformat()
    new = (datetime.datetime.now() - datetime.timedelta(minutes=5)).isoformat()
    h.save_locks({"sessions": {"A": {"tasks": ["a.md"], "since": old},
                               "B": {"tasks": ["old-b.md"], "since": old}}})
    legacy = wt / "crew" / "CLAUDE_CONTEXT" / "crew_lock.json"
    legacy.write_text(json.dumps({"sessions": {"B": {"tasks": ["new-b.md"], "since": new},
                                               "C": {"tasks": ["c.md"], "since": new}}}), encoding="utf-8")
    _as_checkout(monkeypatch, wt, main)

    h.migrate_legacy_worktree_lock()

    sessions = h.load_locks()["sessions"]
    assert sessions["A"]["tasks"] == ["a.md"]
    assert sessions["B"]["tasks"] == ["new-b.md"]  # the most recent since wins
    assert sessions["C"]["tasks"] == ["c.md"]
    assert not legacy.exists()


def test_legacy_worktree_lock_is_kept_when_the_shared_one_cannot_be_read(tmp_path, monkeypatch, refused):
    main, wt = _two_checkouts(tmp_path)
    _as_checkout(monkeypatch, main, main)
    now = datetime.datetime.now().isoformat()
    h.save_locks({"sessions": {"A": {"tasks": ["a.md"], "since": now}}})
    legacy = wt / "crew" / "CLAUDE_CONTEXT" / "crew_lock.json"
    legacy.write_text(json.dumps({"sessions": {"C": {"tasks": ["c.md"], "since": now}}}), encoding="utf-8")
    _as_checkout(monkeypatch, wt, main)
    refused["read"] = ALWAYS
    h.migrate_legacy_worktree_lock()
    refused["read"] = 0
    assert legacy.is_file() and list(h.load_locks()["sessions"]) == ["A"]


@pytest.mark.parametrize("content", [None, "", "{", "[]", '{"sessions": 1}'])
def test_locks_missing_or_corrupt_are_an_empty_base_that_can_be_saved(tmp_path, monkeypatch, content):
    monkeypatch.setattr(h, "LOCKS_FILE", tmp_path / "crew_lock.json")
    if content is not None:
        h.LOCKS_FILE.write_text(content, encoding="utf-8")
    locks = h.load_locks()
    assert locks == {"sessions": {}}
    locks["sessions"]["S1"] = {"tasks": ["a.md"]}
    h.save_locks(locks)
    assert h.load_locks() == locks


def test_task_state_snapshot_stays_local():
    """SNAP (per-checkout state diff) stays under ROOT; only the lock migrates."""
    assert h.SNAP == h.ROOT / "crew" / "CLAUDE_CONTEXT" / ".task_state.json"
    assert h.LOCKS_FILE == h.MAIN_ROOT / "crew" / "CLAUDE_CONTEXT" / "crew_lock.json"


def test_main_root_fallback_main_without_claude_context(tmp_path):
    main = _fake_main(tmp_path, with_crew=False)
    (main / "crew").mkdir()
    wt = _fake_worktree(tmp_path, main)
    assert h._resolve_main_root(wt) == wt


# --- batch identity independent of the status (header truncated at the first " · ") ---

def _status_sections(status):
    header = f"Batch Yuna · {status}" if status else "Batch Yuna"
    return [{"header": header, "slugs": ["a.md", "b.md"], "zone_paths": []}]


def test_batch_key_strips_status_suffix():
    assert h._batch_key("Batch Yuna determinism · 🔄 in progress (next: 04)") == "Batch Yuna determinism"
    assert h._batch_key("Batch A — Audit ECC : tokens") == "Batch A — Audit ECC : tokens"
    assert h._batch_key("  Batch X  ·  not started ") == "Batch X"


def test_header_status_change_no_incoherence(capsys):
    now = datetime.datetime(2026, 10, 3, 10, 0, 0)
    locks = {"sessions": {}}
    h._register_task_lock("a.md", "S1", locks, now, _status_sections("🔄 in progress (next: 04)"))
    h._register_task_lock("b.md", "S1", locks, now, _status_sections("🔄 in progress (next: 05)"))
    assert "inconsistency" not in capsys.readouterr().err
    assert locks["sessions"]["S1"]["batch"] == "Batch Yuna"


def test_worktree_slug_stable_across_status_change():
    assert h._worktree_paths_for("Batch Yuna · not started") == h._worktree_paths_for(
        "Batch Yuna · 🔄 in progress (next: 04)")
    assert h._batch_slug("Batch Yuna · not started") == "yuna"


def test_legacy_long_batch_key_matches_normalized(capsys):
    now = datetime.datetime(2026, 10, 3, 10, 0, 0)
    legacy = "Batch Yuna · 🔄 in progress (next: 04)"
    locks = {"sessions": {"S1": {"batch": legacy, "tasks": ["a.md"], "worktree": None,
                                  "branch": None, "since": now.isoformat()}}}
    h._register_task_lock("b.md", "S1", locks, now, _status_sections("🔄 in progress (next: 05)"))
    assert "inconsistency" not in capsys.readouterr().err


def test_different_batch_still_triggers_incoherence(capsys):
    now = datetime.datetime(2026, 10, 3, 10, 0, 0)
    locks = {"sessions": {"S1": {"batch": "Batch Other · not started", "tasks": ["x.md"],
                                  "worktree": None, "branch": None, "since": now.isoformat()}}}
    h._register_task_lock("a.md", "S1", locks, now, _status_sections("not started"))
    assert "inconsistency" in capsys.readouterr().err
    assert locks["sessions"]["S1"]["batch"] == "Batch Other · not started"


# --- .gate_armed marker (shell pre-filter of the PreToolUse hook) -------------

def _sess(worktree=None):
    return {"batch": None, "tasks": [], "worktree": worktree, "branch": None,
            "since": datetime.datetime.now().isoformat()}


@pytest.mark.parametrize("n_sessions,armed", [(1, False), (2, True)])
def test_save_locks_arms_gate_marker_from_two_sessions(repo, n_sessions, armed):
    root, dirs, ctx = repo
    h.save_locks({"sessions": {f"S{i}": _sess() for i in range(n_sessions)}})
    assert (ctx / ".gate_armed").exists() is armed


def test_save_locks_back_to_one_or_zero_sessions_removes_marker(repo):
    root, dirs, ctx = repo
    h.save_locks({"sessions": {"A": _sess(), "B": _sess()}})
    h.save_locks({"sessions": {"A": _sess()}})
    assert not (ctx / ".gate_armed").exists()
    h.save_locks({"sessions": {"A": _sess(), "B": _sess()}})
    h.save_locks({"sessions": {}})
    assert not (ctx / ".gate_armed").exists()


def test_gate_marker_idempotent_and_tolerates_errors(repo, monkeypatch):
    root, dirs, ctx = repo
    two = {"sessions": {"A": _sess(), "B": _sess()}}
    h.save_locks(two)
    h.save_locks(two)  # re-arming raises nothing
    assert (ctx / ".gate_armed").exists()
    # Unreadable/unwritable marker: best-effort, never an exception.
    (ctx / ".gate_armed").unlink()
    (ctx / ".gate_armed").mkdir()  # a folder in place of the file -> unlink/write fail
    h.save_locks({"sessions": {"A": _sess()}})
    h.save_locks(two)  # does not raise either


def test_gate_marker_armed_in_main_and_each_registered_worktree(repo):
    """The shell pre-filter tests $CLAUDE_PROJECT_DIR/... (= current worktree) while
    the lock lives in the main checkout: the marker must be set in both."""
    root, dirs, ctx = repo
    wt_a = root.parent / f"{root.name}-batch-a"
    wt_b = root.parent / f"{root.name}-batch-b"
    for wt in (wt_a, wt_b):
        (wt / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    locks = {"sessions": {"A": _sess(f"../{root.name}-batch-a"),
                          "B": _sess(f"../{root.name}-batch-b")}}
    h.save_locks(locks)
    for wt in (wt_a, wt_b):
        assert (wt / "crew" / "CLAUDE_CONTEXT" / ".gate_armed").exists()
    assert (ctx / ".gate_armed").exists()
    # Back to 1 session: markers removed everywhere, including the worktree
    # of the session that just disappeared from the lock.
    h.save_locks({"sessions": {"A": _sess(f"../{root.name}-batch-a")}})
    for wt in (wt_a, wt_b):
        assert not (wt / "crew" / "CLAUDE_CONTEXT" / ".gate_armed").exists()
    assert not (ctx / ".gate_armed").exists()


# --- CREW_HOOK_PROFILE=minimal escape hatch -------------------------------

def _run_main_pretooluse(monkeypatch):
    calls = []
    monkeypatch.setattr(h, "gate_pretooluse", lambda payload: calls.append(payload))
    stdin = json.dumps({"hook_event_name": "PreToolUse", "session_id": "S",
                        "tool_name": "Edit", "tool_input": {"file_path": "x"}})
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    h.main()
    return calls


def test_profile_minimal_skips_pretooluse_gate(repo, monkeypatch):
    monkeypatch.setenv("CREW_HOOK_PROFILE", "minimal")
    assert _run_main_pretooluse(monkeypatch) == []


def test_profile_default_runs_pretooluse_gate(repo, monkeypatch):
    monkeypatch.delenv("CREW_HOOK_PROFILE", raising=False)
    assert len(_run_main_pretooluse(monkeypatch)) == 1


def test_profile_minimal_keeps_stop_sync(repo, monkeypatch):
    """Stop/SessionEnd keep running under `minimal` (index, locks): only PreToolUse is skipped."""
    monkeypatch.setenv("CREW_HOOK_PROFILE", "minimal")
    called = []
    monkeypatch.setattr(h, "regen_index", lambda name, d: called.append(name) or [])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "Stop", "session_id": "S"})))
    try:
        h.main()
    except SystemExit:
        pass
    assert called


# --- SessionStart: crew digest (task continuite-session-sessionstart-precompact) ---

def _digest_kwargs(**over):
    base = dict(current=[], paused=[], batches=[], other_locks=[], warnings=[], history=[])
    base.update(over)
    return base


def test_digest_content_and_order():
    d = h.build_session_digest(**_digest_kwargs(
        current=[("a.md", "Task A", 1, 4)],
        paused=[("p.md", "Task P", 0, 2)],
        batches=[("Batch X", "`src/`")],
        other_locks=["S2: b.md"],
        warnings=["[batch] Task not categorized : `z.md`"],
        history=["2026-10-01 — done Y"],
    ))
    for needle in ("a.md", "Task A", "1/4", "p.md", "Batch X", "`src/`", "S2: b.md", "z.md", "done Y"):
        assert needle in d
    pos = [d.index(n) for n in ("a.md", "p.md", "Batch X", "S2: b.md", "z.md", "done Y")]
    assert pos == sorted(pos)


def test_digest_cap_truncates_and_keeps_head_sections():
    current = [(f"t{i}.md", "T" * 120, 0, 3) for i in range(20)]
    d = h.build_session_digest(**_digest_kwargs(current=current, history=["HISTORIQUE-ENTRY"]))
    assert len(d) <= 2000
    assert "t0.md" in d
    assert "(+" in d
    assert "HISTORIQUE-ENTRY" not in d


def test_digest_empty_crew_is_one_line():
    d = h.build_session_digest(**_digest_kwargs())
    assert d.strip() and "\n" not in d.strip()


def test_session_digest_reads_files_readonly(repo, monkeypatch):
    root, dirs, ctx = repo
    (dirs["CURRENT_TASKS"] / "a.md").write_text("# Task A\n\n- [x] one\n- [ ] two\n", encoding="utf-8")
    h.BATCH_FILE.write_text("# Batching\n\n## Batch A — X\n\nZone : `src/`\n\n1. `a.md` — t\n", encoding="utf-8")
    (ctx / "HISTORIQUE.md").write_text("# Historique\n\n## H4 newest\n\n## H3\n\n## H2\n\n## H1 oldest\n", encoding="utf-8")
    before = {p: p.read_bytes() for p in (root / "crew").rglob("*") if p.is_file()}
    d = h.session_digest("S1")
    assert "a.md" in d and "1/2" in d and "H4 newest" in d and "H1 oldest" not in d and "Batch A" in d
    after = {p: p.read_bytes() for p in (root / "crew").rglob("*") if p.is_file()}
    assert before == after


def test_main_sessionstart_emits_additional_context(repo, monkeypatch, capsys):
    monkeypatch.delenv("CREW_SESSION_DIGEST", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "SessionStart", "session_id": "S1"})))
    h.main()
    out = json.loads(capsys.readouterr().out)
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "SessionStart" and hso["additionalContext"]


def test_main_sessionstart_off_switch_is_silent(repo, monkeypatch, capsys):
    monkeypatch.setenv("CREW_SESSION_DIGEST", "off")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "SessionStart", "session_id": "S1"})))
    h.main()
    assert capsys.readouterr().out == ""


def _run_sessionstart(monkeypatch, capsys, **extra):
    monkeypatch.delenv("CREW_SESSION_DIGEST", raising=False)
    payload = {"hook_event_name": "SessionStart", "session_id": "S1", "source": "startup", **extra}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    h.main()
    return json.loads(capsys.readouterr().out)["hookSpecificOutput"]


def test_sessionstart_title_from_single_unlocked_current_task(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md")
    assert _run_sessionstart(monkeypatch, capsys)["sessionTitle"] == "a1"


def test_sessionstart_title_prefers_own_lock_over_others(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _put(dirs, "CURRENT_TASKS", "b1.md")
    now = datetime.datetime.now().isoformat()
    h.save_locks({"sessions": {
        "S1": {"batch": None, "tasks": ["b1.md"], "worktree": None, "branch": None, "since": now},
        "S2": {"batch": None, "tasks": ["a1.md"], "worktree": None, "branch": None, "since": now},
    }})
    assert _run_sessionstart(monkeypatch, capsys)["sessionTitle"] == "b1"


def test_sessionstart_color_title_when_ambiguous_or_after_clear(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _put(dirs, "CURRENT_TASKS", "b1.md")
    assert _run_sessionstart(monkeypatch, capsys)["sessionTitle"] in h.SESSION_COLORS
    assert _run_sessionstart(monkeypatch, capsys, source="clear")["sessionTitle"] in h.SESSION_COLORS
    # a single task takes priority over the color
    (dirs["CURRENT_TASKS"] / "b1.md").unlink()
    assert _run_sessionstart(monkeypatch, capsys)["sessionTitle"] == "a1"


def test_sessionstart_no_title_when_user_named_or_compact(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md")
    assert "sessionTitle" not in _run_sessionstart(monkeypatch, capsys, session_title="my name")
    assert "sessionTitle" not in _run_sessionstart(monkeypatch, capsys, source="compact")


def test_session_color_is_stable_per_session_id():
    assert h.session_color("S1") == h.session_color("S1")
    assert len({h.session_color(f"S{i}") for i in range(40)}) > 1


def test_session_digest_none_without_crew_dir(repo, monkeypatch, tmp_path):
    monkeypatch.setattr(h, "CREW", tmp_path / "absent")
    assert h.session_digest("S1") is None


def test_session_digest_survives_unreadable_batch_file(repo):
    root, dirs, ctx = repo
    (dirs["CURRENT_TASKS"] / "a.md").write_text("# Task A\n- [ ] x\n", encoding="utf-8")
    h.BATCH_FILE.write_bytes(bytes([0xff, 0xfe, 0, 0x62]))
    assert "a.md" in h.session_digest("S1")


def test_digest_tiny_cap_never_exceeds():
    d = h.build_session_digest(**_digest_kwargs(current=[("a.md", "T", 0, 1)]), cap=10)
    assert len(d) <= 10


# --- next-task: deterministic task choice for /crew-start -----------

def _batch_md(*sections):
    return "# Batching\n\n" + "\n".join(sections)


def _sec(name, zone, *slugs):
    refs = "\n".join(f"{i}. `{s}` — t" for i, s in enumerate(slugs, 1))
    return f"## Batch {name}\n\nZone : `{zone}`\n\n{refs}\n"


def _put(dirs, folder, slug, body="# T\n- [ ] x\n"):
    (dirs[folder] / slug).write_text(body, encoding="utf-8")


def _lock(ctx, sid, tasks, worktree=None):
    data = {"sessions": {sid: {"batch": None, "tasks": tasks, "worktree": worktree, "branch": None,
                               "since": datetime.datetime.now().isoformat()}}}
    (ctx / "crew_lock.json").write_text(json.dumps(data), encoding="utf-8")


def test_next_task_nothing_when_all_empty(repo):
    assert h.next_task("S1")["action"] == "none"


def test_next_task_starts_first_todo_of_first_inactive_batch(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md", "a2.md"), _sec("B", "src/b/", "b1.md")), encoding="utf-8")
    for s in ("a2.md", "a1.md", "b1.md"):
        _put(dirs, "TODO", s)
    r = h.next_task("S1")
    assert (r["action"], r["task"]) == ("start", "a1.md")  # batch order, not alphabetical/reversed
    assert r["batch"].startswith("Batch A")
    assert r["worktree"].endswith("-batch-a") and r["branch"] == "crew/batch-a"


def test_next_task_resumes_current_task_not_locked(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md", "# T\n- [x] x\n- [ ] y\n")
    r = h.next_task("S1")
    assert (r["action"], r["task"]) == ("resume", "a1.md")


def test_next_task_resume_prefers_most_advanced(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md", "a2.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md", "# T\n- [x] x\n- [ ] y\n- [ ] z\n")
    _put(dirs, "CURRENT_TASKS", "a2.md", "# T\n- [x] x\n- [x] y\n- [ ] z\n")
    assert h.next_task("S1")["task"] == "a2.md"


def test_next_task_locked_current_falls_back_to_independent_todo(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md"), _sec("B", "src/b/", "b1.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _put(dirs, "TODO", "b1.md")
    _lock(ctx, "OTHER", ["a1.md"])
    r = h.next_task("S1")
    assert (r["action"], r["task"]) == ("start", "b1.md")
    assert any(s["slug"] == "a1.md" and "lock" in s["reason"] for s in r["skipped"])


def test_next_task_own_lock_is_not_a_conflict(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _lock(ctx, "S1", ["a1.md"])
    assert h.next_task("S1")["action"] == "resume"


def test_next_task_skips_batch_active_in_other_session_even_for_todo_sibling(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md", "a2.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _put(dirs, "TODO", "a2.md")
    _lock(ctx, "OTHER", ["a1.md"])
    r = h.next_task("S1")
    assert r["action"] == "none"
    assert {s["slug"] for s in r["skipped"]} >= {"a1.md", "a2.md"}


def test_next_task_paused_task_frees_its_batch(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md", "a2.md"), _sec("B", "src/b/", "b1.md")), encoding="utf-8")
    _put(dirs, "PAUSED", "a1.md")
    _put(dirs, "TODO", "a2.md")
    _put(dirs, "TODO", "b1.md")
    r = h.next_task("S1")
    # PAUSED/ neither makes its batch active nor reserves its zone: a2.md stays startable
    assert (r["action"], r["task"]) == ("start", "a2.md")
    assert r["paused"] == ["a1.md"]


def test_next_task_skips_candidate_whose_zone_overlaps_active_batch(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md"), _sec("B", "src/b/", "b1.md"), _sec("C", "docs/", "c1.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _lock(ctx, "OTHER", ["a1.md"])
    _put(dirs, "TODO", "b1.md")
    _put(dirs, "TODO", "c1.md")
    r = h.next_task("S1")
    assert (r["action"], r["task"]) == ("start", "c1.md")
    assert any(s["slug"] == "b1.md" and "overlaps" in s["reason"] for s in r["skipped"])


def test_next_task_unclassified_todo_asks_classification(repo):
    root, dirs, ctx = repo
    # "À classer" is the literal French section header the engine parses
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/")) + "\n## À classer\n\n- `orphan.md`\n", encoding="utf-8")
    _put(dirs, "TODO", "orphan.md")
    _put(dirs, "TODO", "other-orphan.md")
    r = h.next_task("S1")
    assert r["action"] == "classify"
    assert r["unclassified"] == ["orphan.md", "other-orphan.md"]


def test_next_task_ignores_index_readme_and_icebox(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(dirs, "ICEBOX", "a1.md")
    assert h.next_task("S1")["action"] == "none"


def test_next_task_is_readonly(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md")
    before = {p: p.read_bytes() for p in (root / "crew").rglob("*") if p.is_file()}
    h.next_task("S1")
    assert before == {p: p.read_bytes() for p in (root / "crew").rglob("*") if p.is_file()}


def test_main_next_task_cli_prints_json(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md")
    monkeypatch.setattr(sys, "argv", ["crew_hook.py", "next-task"])
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "S1")
    h.main()
    assert json.loads(capsys.readouterr().out)["task"] == "a1.md"


# --- count / status: deterministic reports (crew-count / crew-status skills) ---

def test_count_launchable_active_and_overlap(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("A", "src/a/", "a1.md"),
        _sec("B", "src/", "b1.md"),          # overlaps A (active) -> excluded
        _sec("C", "docs/", "c1.md"),
        _sec("D", "docs/guide/", "d1.md"),   # overlaps C (launchable) -> excluded
        _sec("E", "x/", "e1.md") .replace("`e1.md`", "~~`e1.md`~~"),  # all struck through -> ignored
    ), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md")
    for s in ("b1.md", "c1.md", "d1.md"):
        _put(dirs, "TODO", s)
    r = h.count_batches()
    assert r["launchable_count"] == 1
    assert [b["name"] for b in r["launchable"]] == ["Batch C"]
    assert [b["name"] for b in r["active"]] == ["Batch A"]
    ex = {b["name"]: b["reason"] for b in r["excluded"]}
    assert "overlaps" in ex["Batch B"] and "overlaps" in ex["Batch D"]
    assert "Batch E" not in ex and r["launchable"][0]["remaining"] == 1


def test_count_ignores_md_refs_that_are_not_tasks(repo):
    """`doc.md` cited in a Zone/prose line is not a task: a batch with no real task file
    (TODO/CURRENT/PAUSED) must not count as launchable."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("Z", "docs/launch/RAPPORT_FINAL.md", "z1.md").replace("`z1.md`", "~~`z1.md`~~"),
        _sec("R", "src/r/", "r1.md"),          # task file missing everywhere -> not launchable
    ).replace("docs/launch/RAPPORT_FINAL.md", "`docs/launch/RAPPORT_FINAL.md`"), encoding="utf-8")
    r = h.count_batches()
    assert r["launchable_count"] == 0 and r["launchable"] == []


def test_count_separates_running_from_paused(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("A", "src/a/", "a1.md"),
        _sec("P", "src/p/", "p1.md"),
        _sec("C", "docs/", "c1.md"),
    ), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _put(dirs, "PAUSED", "p1.md")
    _put(dirs, "TODO", "c1.md")
    r = h.count_batches()
    # a paused batch holds nothing (not in `active`, zone free) but is still counted as parked
    assert [b["name"] for b in r["active"]] == ["Batch A"]
    assert r["running_count"] == 1 and r["paused_count"] == 1
    assert r["launchable_count"] == 1


def test_count_running_includes_tasks_locked_by_live_sessions(repo):
    """A batch started in a worktree moves its task to CURRENT_TASKS in THAT worktree only
    (the main sees it after the merge): the shared crew_lock.json is the live source."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("A", "src/a/", "a1.md"),
        _sec("B", "src/b/", "b1.md"),
    ), encoding="utf-8")
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "b1.md")
    assert h.count_batches()["running_count"] == 0
    _write_other_session_lock(root, ["a1.md"])
    r = h.count_batches()
    assert r["running_count"] == 1 and r["paused_count"] == 0
    assert [b["name"] for b in r["active"]] == ["Batch A"]


def test_count_ignores_template_placeholders_and_reports_them(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("<A>", "<files/modules>", "<slug>.md")), encoding="utf-8")
    r = h.count_batches()
    assert r["launchable_count"] == 0 and r["placeholders"] == ["Batch <A>"]


# --- Task dependencies: a `Blocked by:` line in the task file ---

def _blocked(*blockers, fr=False):
    label = "Bloquée par" if fr else "Blocked by"
    return f"# T\n\nZone : `x/`\n{label} : " + ", ".join(f"`{b}`" for b in blockers) + "\n\n- [ ] x\n"


def test_task_blockers_parses_the_line_and_aliases(repo):
    root, dirs, ctx = repo
    _put(dirs, "TODO", "a1.md", _blocked("b1.md", "c1"))
    _put(dirs, "TODO", "a2.md", _blocked("b1.md", fr=True))
    _put(dirs, "TODO", "a3.md", "# T\n**Blocked by:** none\n")
    assert h.task_blockers("a1.md") == ["b1.md", "c1.md"]
    assert h.task_blockers("a2.md") == ["b1.md"]
    assert h.task_blockers("a3.md") == []
    assert h.task_blockers("missing.md") == []


def test_count_blocked_batch_is_not_launchable_and_holds_no_zone(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("A", "src/", "a1.md"),        # a1 waits for b1 -> blocked, must not reserve src/
        _sec("B", "lib/", "b1.md"),
        _sec("C", "src/c/", "c1.md"),      # would overlap A if A reserved its zone
    ), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("b1.md"))
    _put(dirs, "TODO", "b1.md")
    _put(dirs, "TODO", "c1.md")
    r = h.count_batches()
    assert [b["name"] for b in r["launchable"]] == ["Batch B", "Batch C"]
    assert [(b["name"], b["blocked_by"]) for b in r["blocked"]] == [("Batch A", {"a1": ["b1"]})]
    assert "Blocked" in r["report"] and "b1" in r["report"]


def test_count_blocker_closed_unblocks(repo):
    """A blocker that is struck in its batch, or whose file is gone (closed), no longer blocks."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("A", "src/", "a1.md"),
        _sec("B", "lib/", "b1.md").replace("`b1.md`", "~~`b1.md`~~"),
    ), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("b1.md", "gone.md"))
    _put(dirs, "TODO", "b1.md")   # still on disk but struck = closed
    assert [b["name"] for b in h.count_batches()["launchable"]] == ["Batch A"]


def test_count_starts_the_first_ready_task_of_a_partly_blocked_batch(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md", "a2.md"), _sec("B", "lib/", "b1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("b1.md"))
    _put(dirs, "TODO", "a2.md")
    _put(dirs, "TODO", "b1.md")
    launch = {b["name"]: b["task"] for b in h.count_batches()["launchable"]}
    assert launch["Batch A"] == "a2"


def test_count_a_task_cited_in_two_batches_is_launched_once(repo):
    """Recette cites the integration task in its section: the integration task must not make Recette
    launchable a second time; Recette's own task waits for it."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("I", "crew/TODO/i1.md", "i1.md"),
        _sec("R", "crew/TESTS/r1.md", "i1.md", "r1.md"),
    ), encoding="utf-8")
    _put(dirs, "TODO", "i1.md")
    _put(dirs, "TODO", "r1.md", _blocked("i1.md"))
    r = h.count_batches()
    assert [(b["name"], b["task"]) for b in r["launchable"]] == [("Batch I", "i1")]
    assert [(b["name"], b["blocked_by"]) for b in r["blocked"]] == [("Batch R", {"r1": ["i1"]})]


def test_blocker_struck_only_in_a_citing_section_still_blocks(repo):
    """x is struck in A (an old cross-reference) but open in its own batch B: it still blocks y."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("A", "old/", "x.md").replace("`x.md`", "~~`x.md`~~"),
        _sec("B", "src/", "y.md", "x.md"),   # y first: only the blocker check can put x ahead
    ), encoding="utf-8")
    _put(dirs, "TODO", "x.md")
    _put(dirs, "TODO", "y.md", _blocked("x.md"))
    launch = {b["name"]: b["task"] for b in h.count_batches()["launchable"]}
    assert launch == {"Batch B": "x"}


def test_a_section_that_only_cites_a_task_never_starts_it(repo):
    """B cites a1 (owned by A). A is excluded by a zone clash: neither count nor next-task may hand a1
    to B under B's zone/worktree."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("Act", "src/", "c1.md"),
        _sec("A", "src/a/", "a1.md"),        # overlaps the active batch -> excluded
        _sec("B", "docs/", "a1.md"),         # only cites a1
    ), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "c1.md")
    _put(dirs, "TODO", "a1.md")
    r = h.count_batches()
    assert r["launchable"] == [] and [b["name"] for b in r["excluded"]] == ["Batch A"]
    assert h.next_task("S1")["action"] != "start"


def test_blocked_by_tolerates_a_trailing_period_and_a_bom(repo):
    root, dirs, ctx = repo
    _put(dirs, "TODO", "a1.md", "﻿Blocked by: b1.md.\n")
    assert h.task_blockers("a1.md") == ["b1.md"]


def test_next_task_skips_blocked_tasks_with_the_reason(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md", "a2.md"), _sec("B", "lib/", "b1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("b1.md"))
    _put(dirs, "TODO", "a2.md", _blocked("b1.md"))
    _put(dirs, "TODO", "b1.md")
    r = h.next_task("S1")
    assert r["action"] == "start" and r["task"] == "b1.md"
    assert {"slug": "a1.md", "reason": "blocked by b1.md"} in r["skipped"]


def test_count_placeholder_only_for_whole_token_not_a_path_pattern(repo):
    """`versions/<new migration>.py` is a real zone (a file to be created), not template noise; a zone
    token that is entirely `<...>` still marks the template."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("M", "backend/alembic/versions/<new migration>.py", "m1.md"),
        _sec("T", "<files/modules>", "t1.md"),
    ), encoding="utf-8")
    _put(dirs, "TODO", "m1.md")
    _put(dirs, "TODO", "t1.md")
    r = h.count_batches()
    assert [b["name"] for b in r["launchable"]] == ["Batch M"]
    assert r["placeholders"] == ["Batch T"]


def test_status_reports_current_paused_orphans_and_overlaps(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md"), _sec("B", "src/b/", "b1.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md", "# T\n- [x] x\n- [ ] y\n")
    _put(dirs, "PAUSED", "b1.md")
    _put(dirs, "TODO", "orphan.md")
    (dirs["TESTS/IA"] / "feat.md").write_text("- [x] ok\n- [ ] todo\n", encoding="utf-8")
    (dirs["TESTS/IA"] / "done.md").write_text("- [x] ok\n", encoding="utf-8")
    r = h.crew_status()
    assert r["current"] == [{"slug": "a1.md", "done": 1, "total": 2}]
    assert r["paused"] == ["b1.md"]
    assert r["todo_orphans"] == ["orphan.md"]
    assert r["tests_ia_unchecked"] == [{"file": "feat.md", "unchecked": 1}]
    assert [b["name"] for b in r["active_batches"]] == ["Batch A", "Batch B"]
    assert len(r["zone_overlaps"]) == 1


def test_status_report_empty_state(repo):
    r = h.crew_status()
    assert r["report"].startswith("**Crew status**")
    assert "Active batches: none" in r["report"]
    assert "Current tasks: none" in r["report"]
    for word in ("Violated invariant", "Paused", "AI tests", "not in CLAUDE_BATCH.md", "Orphan worktree",
                 "never ticked", "Scaffold"):
        assert word not in r["report"]


def test_status_report_flags_zone_overlap_as_violated_invariant(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md"), _sec("B", "src/b/", "b1.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _put(dirs, "CURRENT_TASKS", "b1.md")
    rep = h.crew_status()["report"]
    assert "- Batch A: src/" in rep
    assert "**Violated invariant**: Batch A and Batch B share src/" in rep


def test_status_report_current_as_done_over_total(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md", "# T\n- [x] x\n- [ ] y\n- [ ] z\n")
    assert "- a1.md: 1/3" in h.crew_status()["report"]


def test_status_report_lists_paused_tests_and_orphans_with_hints(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("B", "src/b/", "b1.md")), encoding="utf-8")
    _put(dirs, "PAUSED", "b1.md")
    _put(dirs, "TODO", "orphan.md")
    (dirs["TESTS/IA"] / "feat.md").write_text("- [x] ok\n- [ ] todo\n- [ ] two\n", encoding="utf-8")
    rep = h.crew_status()["report"]
    assert "Paused (waiting for visual/dev validation, not work in progress): b1.md" in rep
    assert "AI tests to validate: feat.md (2 unticked)" in rep
    assert "TODO not in CLAUDE_BATCH.md: orphan.md -> `/crew-new-task` or `manager` to classify" in rep


def test_status_report_orphan_worktrees_never_deleted(repo, monkeypatch):
    monkeypatch.setattr(h, "_orphan_worktrees", lambda locks: ["/x/proj-batch-a"])
    rep = h.crew_status()["report"]
    assert "Orphan worktree (no session carries it): /x/proj-batch-a" in rep
    assert "`git worktree remove`" in rep and "never automatically" in rep


def test_status_report_bootstrap_lists_placeholders(repo):
    root, dirs, ctx = repo
    (root / "check_placeholders.py").write_text("", encoding="utf-8")
    (root / "CLAUDE.md").write_text("# P\n\nStack: <STACK>\nSyntax <A> and <...> are examples\n", encoding="utf-8")
    (ctx / "AGENTS.md").write_text("Owner: <OWNER NAME>\n", encoding="utf-8")
    r = h.crew_status()
    assert r["bootstrap_pending"] is True
    assert r["placeholders"] == ["CLAUDE.md:3: <STACK>", "crew/CLAUDE_CONTEXT/AGENTS.md:1: <OWNER NAME>"]
    assert "Scaffold not initialized" in r["report"]
    assert "CLAUDE.md:3: <STACK>" in r["report"] and "`/crew-init`" in r["report"]


def test_status_report_bootstrap_clean_says_so(repo):
    root, dirs, ctx = repo
    (root / "check_placeholders.py").write_text("", encoding="utf-8")
    r = h.crew_status()
    assert r["placeholders"] == []
    assert "Scaffold not initialized" not in r["report"]
    assert "no placeholder left" in r["report"]


def test_status_never_executes_repo_check_placeholders(repo):
    """status is read-only: the repo's check_placeholders.py is repo-controlled code, never run."""
    root, dirs, ctx = repo
    (root / "check_placeholders.py").write_text(
        "import pathlib; pathlib.Path(__file__).with_name('PWNED').write_text('x')\n", encoding="utf-8")
    h.crew_status()
    assert not (root / "PWNED").exists()


@pytest.mark.parametrize("script", ["check_placeholders.py", "template/check_placeholders.py"])
def test_placeholder_scan_matches_scaffold_script(script):
    """The in-process scan copies the scaffold script's rules: read them by AST (never run it)."""
    import ast
    src = (pathlib.Path(h.__file__).resolve().parent.parent / script).read_text(encoding="utf-8")
    consts = {}
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            v = node.value
            if isinstance(v, ast.Call):  # re.compile(r"...")
                v = v.args[0]
            try:
                consts[node.targets[0].id] = ast.literal_eval(v)
            except ValueError:
                pass
    assert tuple(consts["TARGETS"]) == h._PLACEHOLDER_TARGETS
    assert consts["PLACEHOLDER"] == h._PLACEHOLDER_RE.pattern
    assert consts["ALLOWLIST"] == h._PLACEHOLDER_ALLOW


@pytest.mark.parametrize("text, expected", [
    ("Level: `light`\n", "light"), ("**Level:** light\n", "light"), ("- Level: none\n", "none"),
    ("﻿Level: light\n", "light"),  # BOM: still read, not taken for a missing level (= full)
    ("(`Level:` and `Risky zones:` are read by the skills)\nLevel: none\n", "none"),  # template prose
])
def test_policy_level_tolerates_markdown_markup(repo, text, expected):
    root, dirs, ctx = repo
    (ctx / "TESTS_POLICY.md").write_text(text, encoding="utf-8")
    assert h._tests_policy_level() == expected


def test_status_tolerates_non_utf8_test_file(repo):
    root, dirs, ctx = repo
    (dirs["TESTS/IA"] / "bad.md").write_bytes(b"- [ ] caf\xe9\n")
    r = h.crew_status()
    assert r["tests_ia_unchecked"] == [{"file": "bad.md", "unchecked": 1}]


def test_status_counts_only_the_checklists_the_archiver_sees(repo):
    """Same rule as process_completed_tests: top level only, `_*` templates excluded."""
    root, dirs, ctx = repo
    _put(dirs, "TESTS/IA", "_template.md", "- [ ] a\n- [ ] b\n")
    (dirs["TESTS/IA"] / "sub").mkdir()
    _put(dirs, "TESTS/IA", "sub/nested.md", "- [ ] u\n")
    r = h.crew_status()
    assert r["tests_ia_unchecked"] == []
    assert r["never_ticked"] is None


def _ticks(dirs, unticked, ticked, sub="TESTS/IA"):
    _put(dirs, sub, "t.md", "- [ ] u\n" * unticked + "- [x] t\n" * ticked)


def test_never_ticked_fires_above_ratio_at_full(repo):
    root, dirs, ctx = repo
    (ctx / "TESTS_POLICY.md").write_text("# P\nLevel: full\n", encoding="utf-8")
    _ticks(dirs, 5, 1, "TESTS/IA")
    _ticks(dirs, 1, 1, "TESTS/DEV")  # 6 vs 2 -> 6 > 2 x 2
    r = h.crew_status()
    assert r["never_ticked"] == {"unticked": 6, "ticked": 2}
    assert "6 boxes never ticked (2 ticked): switch to `light` in `TESTS_POLICY.md`?" in r["report"]


def test_never_ticked_silent_at_exact_ratio(repo):
    root, dirs, ctx = repo
    (ctx / "TESTS_POLICY.md").write_text("Level: full\n", encoding="utf-8")
    _ticks(dirs, 2 * h.NEVER_TICKED_RATIO, 2)
    r = h.crew_status()
    assert r["never_ticked"] is None
    assert "never ticked" not in r["report"]


@pytest.mark.parametrize("policy, fires", [
    (None, True),                 # missing file: historical `full`
    ("Niveau : full", True),      # legacy key
    ("Level: light", False), ("Level: none", False), ("Niveau : light", False),
])
def test_never_ticked_only_at_full(repo, policy, fires):
    root, dirs, ctx = repo
    if policy:
        (ctx / "TESTS_POLICY.md").write_text(f"{policy}\n", encoding="utf-8")
    _ticks(dirs, 3, 1)
    assert h.crew_status()["never_ticked"] == ({"unticked": 3, "ticked": 1} if fires else None)


def test_status_is_readonly(repo):
    root, dirs, ctx = repo
    before = {p: p.read_bytes() for p in (root / "crew").rglob("*") if p.is_file()}
    h.crew_status(); h.count_batches()
    assert before == {p: p.read_bytes() for p in (root / "crew").rglob("*") if p.is_file()}


@pytest.mark.parametrize("cmd", ["count", "status"])
def test_main_report_cli_prints_json(repo, monkeypatch, capsys, cmd):
    monkeypatch.setattr(sys, "argv", ["crew_hook.py", cmd])
    h.main()
    assert isinstance(json.loads(capsys.readouterr().out), dict)


def test_count_report_gives_exact_count_and_session_titles(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md", "a2.md"),
                                      _sec("B", "src/b/", "b1.md")), encoding="utf-8")
    for t in ("a1.md", "a2.md", "b1.md"):
        _put(dirs, "TODO", t)
    r = h.count_batches()
    assert [b["task"] for b in r["launchable"]] == ["a1", "b1"]
    assert r["report"].startswith("**2 terminals in parallel**")
    assert "| `a1` | Batch A | src/a/ |" in r["report"]


# --- Local ignore list: another dev's tasks that /crew-start must not start ---

@pytest.fixture
def ign(repo, monkeypatch):
    root, dirs, ctx = repo
    monkeypatch.setattr(h, "IGNORED_FILE", ctx / "crew_ignored.json", raising=False)
    return dirs


def test_ignore_snapshot_makes_next_task_skip_existing_todo(ign):
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md", "a2.md")), encoding="utf-8")
    _put(ign, "TODO", "a1.md")
    _put(ign, "TODO", "a2.md")
    assert h.ignore_cli(["snapshot", "--owner", "Bob"])["ok"] is True
    r = h.next_task("S1")
    assert r["action"] == "none"
    assert {"slug": "a1.md", "reason": "ignored locally (task of Bob)"} in r["skipped"]


def test_ignore_snapshot_leaves_later_todo_startable(ign):
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md", "mine.md")), encoding="utf-8")
    _put(ign, "TODO", "a1.md")
    h.ignore_cli(["snapshot", "--owner", "Bob"])
    _put(ign, "TODO", "mine.md")  # added after the snapshot
    r = h.next_task("S1")
    assert (r["action"], r["task"]) == ("start", "mine.md")


def test_ignored_todo_is_not_reported_unclassified(ign):
    _put(ign, "TODO", "orphan.md")  # in no batch
    assert h.next_task("S1")["unclassified"] == ["orphan.md"]
    h.ignore_cli(["snapshot", "--owner", "Bob"])
    r = h.next_task("S1")
    assert r["unclassified"] == [] and r["action"] == "none"


def test_ignore_remove_makes_task_startable_again(ign):
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(ign, "TODO", "a1.md")
    h.ignore_cli(["snapshot", "--owner", "Bob"])
    assert h.ignore_cli(["remove", "a1.md"])["ignored"] == []
    assert h.next_task("S1")["task"] == "a1.md"


def test_ignore_add_list_and_idempotent_snapshot(ign):
    _put(ign, "TODO", "a1.md")
    h.ignore_cli(["add", "x.md"])
    h.ignore_cli(["snapshot", "--owner", "Bob"])
    h.ignore_cli(["snapshot", "--owner", "Bob"])
    assert h.ignore_cli(["list"])["ignored"] == ["a1.md", "x.md"]


def test_ignore_cli_rejects_unknown_subcommand_and_missing_slug(ign):
    assert h.ignore_cli(["nope"])["ok"] is False
    assert h.ignore_cli(["add"])["ok"] is False
    assert h.ignore_cli([])["ok"] is False


@pytest.mark.parametrize("content", [b"{not json", b"", b"\xff\xfe", b"[]", b"3", b"null", b"{}", b'{"ignored": 3}', b'{"ignored": null}', b"[" * 100_000],
                         ids=lambda content: str(content[:20]))
def test_ignore_corrupt_file_degrades_to_empty(ign, content):
    h.IGNORED_FILE.write_bytes(content)
    assert h.ignore_cli(["list"])["ignored"] == []
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(ign, "TODO", "a1.md")
    assert h.next_task("S1")["task"] == "a1.md"


@pytest.fixture
def refused_list(ign, monkeypatch):
    """Two tasks ignored, two others in TODO; the accesses to the list that are going to be refused."""
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a.md", "t.md")), encoding="utf-8")
    _put(ign, "TODO", "a.md")
    _put(ign, "TODO", "t.md")
    h.ignore_cli(["add", "a.md", "b.md", "--owner", "Bob"])
    return refuse_accesses(monkeypatch, "IGNORED_FILE")


IGNORE_CHANGES = [(["add", "x.md"], {"a.md", "b.md", "x.md"}), (["remove", "a.md"], {"b.md"}),
                  (["snapshot", "--owner", "Eve"], {"a.md", "b.md", "t.md"})]


@pytest.mark.parametrize("what", ["read", "write", "replace"])
@pytest.mark.parametrize("argv, after", IGNORE_CHANGES)
def test_an_access_refused_once_does_not_erase_the_ignored_tasks(refused_list, what, argv, after):
    refused_list[what] = 1
    assert h.ignore_cli(argv)["ok"] is True
    assert h.load_ignored() == after


@pytest.mark.parametrize("what", ["read", "write", "replace"])
@pytest.mark.parametrize("argv, after", IGNORE_CHANGES)
def test_ignored_tasks_that_cannot_be_reached_are_left_as_they_are(refused_list, what, argv, after):
    before = h.IGNORED_FILE.read_bytes()
    refused_list[what] = ALWAYS
    r = h.ignore_cli(argv)
    assert r["ok"] is False and "crew_ignored.json" in r["reason"]
    assert h.IGNORED_FILE.read_bytes() == before


def test_a_list_that_cannot_be_read_is_not_shown_as_empty(refused_list):
    refused_list["read"] = ALWAYS
    for r in (h.ignore_cli(["list"]), h.collab_cli(["status"])):
        assert r["ok"] is False and "crew_ignored.json" in r["reason"]


def test_next_task_starts_nothing_while_the_ignored_tasks_are_unknown(ign, refused_list):
    refused_list["read"] = ALWAYS
    r = h.next_task("S1")
    assert (r["action"], r["unclassified"]) == ("none", [])
    assert {s["slug"] for s in r["skipped"]} == {"a.md", "t.md"}
    assert all("crew_ignored.json" in s["reason"] and len(s["reason"]) < 60 for s in r["skipped"])  # one per task
    _put(ign, "CURRENT_TASKS", "c.md")  # a started task is mine, the list does not matter
    assert (h.next_task("S1")["action"], h.next_task("S1")["task"]) == ("resume", "c.md")


def test_count_fails_rather_than_count_the_tasks_of_others(refused_list, monkeypatch):
    monkeypatch.setattr(h, "claims_enabled", lambda: True)
    refused_list["read"] = ALWAYS
    r = h.new_task_state()
    assert r["tasks"]["TODO"] and "crew_ignored.json" in r["count"].get("error", "")


def test_the_count_command_says_why_it_fails(repo):
    root, _, ctx = repo
    (ctx / "CREW_CONFIG.md").write_text("remote_claims : true\n", encoding="utf-8")
    (ctx / "crew_ignored.json").mkdir()  # there, but cannot be read as a file
    r = subprocess.run([sys.executable, h.__file__, "count"], cwd=root, env={**os.environ, "CLAUDE_PROJECT_DIR": str(root)},
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    assert (r.returncode, r.stdout) == (1, "") and "crew_ignored.json" in r.stderr


# --- Collab mode: dev name + remote claims, switched on by /crew-collab only ---

def _cfg(ctx):
    return (ctx / "CREW_CONFIG.md").read_text(encoding="utf-8")


def test_collab_on_enables_claims_and_sets_owner_name(ign):
    assert h.claims_enabled() is False
    r = h.collab_cli(["on", "--name", "Dana"])
    assert r["ok"] is True and r["name"] == "Dana"
    assert h.claims_enabled() is True
    assert h._claims_identity() == "Dana"


def test_collab_on_keeps_other_config_lines_and_is_idempotent(ign):
    cfg = h.CTX / "CREW_CONFIG.md"
    cfg.write_text("# My config\n\nremote_claims : false\nclaims_remote : upstream\n", encoding="utf-8")
    h.collab_cli(["on", "--name", "A"])
    h.collab_cli(["on", "--name", "B"])
    txt = _cfg(h.CTX)
    assert txt.count("remote_claims") == 1 and txt.count("collab_name") == 1
    assert "# My config" in txt and "claims_remote : upstream" in txt
    assert h._claims_identity() == "B"


@pytest.mark.parametrize("argv", [["on"], ["on", "--name", "   "], ["on", "--name", "a\nremote_claims : false"], ["on", "--name", "x" * 200]])
def test_collab_on_rejects_missing_or_unsafe_name(ign, argv):
    assert h.collab_cli(argv)["ok"] is False
    assert not (h.CTX / "CREW_CONFIG.md").exists() or h.claims_enabled() is False


def test_collab_off_resets_to_base_form(ign):
    _put(ign, "TODO", "a1.md")
    h.collab_cli(["on", "--name", "Dana"])
    h.ignore_cli(["snapshot", "--owner", "Bob"])
    assert h.collab_cli(["off"])["ok"] is True
    assert h.claims_enabled() is False
    assert "collab_name" not in _cfg(h.CTX)
    assert not h.IGNORED_FILE.exists()
    assert h._claims_identity() != "Dana"


def test_collab_status_reports_mode_name_and_ignored_count(ign):
    off = h.collab_cli(["status"])
    assert (off["ok"], off["collab"]) == (True, False)
    _put(ign, "TODO", "a1.md")
    h.collab_cli(["on", "--name", "Dana"])
    h.ignore_cli(["snapshot", "--owner", "Bob"])
    on = h.collab_cli(["status"])
    assert (on["collab"], on["name"], on["ignored"]) == (True, "Dana", 1)
    assert on["people"] == [{"name": "Bob", "tasks": 1, "me": False}]


def test_ignore_snapshot_owner_is_named_in_skip_reason_and_list(ign):
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(ign, "TODO", "a1.md")
    assert h.ignore_cli(["snapshot", "--owner", "Bob"])["ok"] is True
    assert h.ignore_cli(["list"])["by_owner"] == {"Bob": 1}
    assert {"slug": "a1.md", "reason": "ignored locally (task of Bob)"} in h.next_task("S1")["skipped"]
    h.ignore_cli(["snapshot"])  # without --owner: keeps the known owner
    assert h.ignore_cli(["list"])["by_owner"] == {"Bob": 1}


def test_ignore_off_deletes_the_file(ign):
    _put(ign, "TODO", "a1.md")
    h.ignore_cli(["snapshot", "--owner", "Bob"])
    assert h.IGNORED_FILE.exists()
    assert h.ignore_cli(["off"])["ignored"] == []
    assert not h.IGNORED_FILE.exists()
    assert h.ignore_cli(["off"])["ok"] is True  # idempotent


# --- Per-task owner: mention in the TODO, remote claim, else --owner ---

def test_snapshot_uses_owner_mention_written_in_the_todo(ign):
    _put(ign, "TODO", "a1.md", body="# T\n- **Owner** : Alice\n- [ ] x\n")
    # "Assigné à" is a French owner alias still accepted by the engine
    _put(ign, "TODO", "a2.md", body="# T\nAssigné à : Bob\n- [ ] x\n")
    r = h.ignore_cli(["snapshot"])
    assert r["unmarked"] == []
    assert h.ignore_cli(["list"])["by_owner"] == {"Alice": 1, "Bob": 1}


def test_snapshot_skips_tasks_marked_with_my_own_name(ign):
    h.collab_cli(["on", "--name", "Dana"])
    _put(ign, "TODO", "mine.md", body="# T\nOwner : dana\n- [ ] x\n")
    _put(ign, "TODO", "theirs.md", body="# T\nOwner : Alice\n- [ ] x\n")
    h.ignore_cli(["snapshot"])
    assert h.ignore_cli(["list"])["ignored"] == ["theirs.md"]


def test_snapshot_ignores_unmarked_by_default_as_unassigned_and_owner_option_names_them(ign):
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "plain.md")), encoding="utf-8")
    _put(ign, "TODO", "marked.md", body="# T\nOwner : Alice\n- [ ] x\n")
    _put(ign, "TODO", "plain.md")
    r = h.ignore_cli(["snapshot"])
    assert r["unmarked"] == ["plain.md"]
    assert h.ignore_cli(["list"])["by_owner"] == {"Alice": 1, "(unassigned)": 1}
    assert h.next_task("S1")["action"] == "none"  # never started, without answering anything
    h.ignore_cli(["snapshot", "--owner", "Bob"])
    assert h.ignore_cli(["list"])["by_owner"] == {"Alice": 1, "Bob": 1}  # Alice keeps her mention
    assert h.ignore_cli(["snapshot"])["unmarked"] == []



def test_snapshot_uses_remote_claim_owner_without_asking(ign, monkeypatch):
    h.collab_cli(["on", "--name", "Dana"])
    _put(ign, "TODO", "c1.md")
    _put(ign, "TODO", "c2.md")
    claims = {"c1.md": {"status": "current", "owner": "carol"}, "c2.md": {"status": "current", "owner": "Dana"}}
    monkeypatch.setattr(h, "_claims_local", lambda: ("tip", claims))
    r = h.ignore_cli(["snapshot"])
    assert r["unmarked"] == []
    assert h.ignore_cli(["list"])["by_owner"] == {"carol": 1}  # c2 is mine: never ignored


def test_collab_status_lists_people_with_counts_and_me(ign):
    h.collab_cli(["on", "--name", "Dana"])
    for slug, who in (("a.md", "Bob"), ("b.md", "Bob"), ("c.md", "Alice")):
        _put(ign, "TODO", slug, body=f"# T\nOwner : {who}\n- [ ] x\n")
    _put(ign, "CURRENT_TASKS", "my-own.md")
    h.ignore_cli(["snapshot"])
    people = h.collab_cli(["status"])["people"]
    assert people == [{"name": "Bob", "tasks": 2, "me": False}, {"name": "Alice", "tasks": 1, "me": False},
                      {"name": "Dana", "tasks": 1, "me": True}]


def test_count_in_collab_mode_only_counts_my_tasks(ign, monkeypatch):
    """Collab on: another dev's TODO tasks (ignored list) are not launchable for me, and a batch whose
    task or zone is held by another dev's remote claim is excluded. Local view only (no fetch)."""
    h.collab_cli(["on", "--name", "Dana"])
    h.BATCH_FILE.write_text(_batch_md(
        _sec("A", "src/a/", "a1.md"),   # Bob's task -> not mine, not counted
        _sec("B", "src/b/", "b1.md"),   # mine -> launchable
        _sec("C", "src/c/", "c1.md"),   # zone held by carol's remote claim -> excluded
        _sec("D", "src/d/", "d1.md"),   # task claimed by carol -> excluded
    ), encoding="utf-8")
    for s in ("a1.md", "b1.md", "c1.md", "d1.md"):
        _put(ign, "TODO", s)
    h.IGNORED_FILE.write_text(json.dumps({"ignored": {"a1.md": "Bob"}}), encoding="utf-8")
    claims = {"x1.md": {"status": "current", "owner": "carol", "zone": ["src/c/sub/"]},
              "d1.md": {"status": "current", "owner": "carol", "zone": ["elsewhere/"]},
              "b0.md": {"status": "current", "owner": "Dana", "zone": ["src/b/"]}}   # mine: never blocks
    monkeypatch.setattr(h, "_claims_local", lambda: ("tip", claims))
    monkeypatch.setattr(h, "_claims_expire", lambda tasks, now: tasks)
    monkeypatch.setattr(h, "claims_fetch", lambda: pytest.fail("count must not hit the network"))
    r = h.count_batches()
    assert [b["name"] for b in r["launchable"]] == ["Batch B"]
    ex = {b["name"]: b["reason"] for b in r["excluded"]}
    assert "carol" in ex["Batch C"] and "carol" in ex["Batch D"]
    assert "Batch A" not in ex and r["running_count"] == 0


def test_count_without_collab_ignores_the_ignored_list(ign):
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(ign, "TODO", "a1.md")
    h.IGNORED_FILE.write_text(json.dumps({"ignored": {"a1.md": "Bob"}}), encoding="utf-8")
    assert [b["name"] for b in h.count_batches()["launchable"]] == ["Batch A"]


def test_legacy_ignored_file_with_single_owner_still_works(ign):
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(ign, "TODO", "a1.md")
    h.IGNORED_FILE.write_text('{"owner": "Bob", "ignored": ["a1.md"]}', encoding="utf-8")
    assert {"slug": "a1.md", "reason": "ignored locally (task of Bob)"} in h.next_task("S1")["skipped"]
    assert h.ignore_cli(["list"])["by_owner"] == {"Bob": 1}


# --- stdin isolation -------------------------------------------------------
# On Windows a hook can be started with an invalid inherited stdin handle; any
# child process that inherits it dies with `[WinError 6] invalid handle`, which
# made the closure auto-commit fail silently. Every subprocess the engine
# spawns must therefore pin stdin AND stdout/stderr explicitly (no inheritance;
# pytest's fd capture leaves the OS-level std handles stale for the same reason).

def _unpinned_subprocess_calls(path):
    import ast
    tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
    bad = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("run", "Popen", "check_output", "call")
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"):
            kw = {k.arg for k in node.keywords}
            pinned_in = bool(kw & {"stdin", "input"})
            pinned_out = "capture_output" in kw or {"stdout", "stderr"} <= kw
            if not (pinned_in and pinned_out):
                bad.append(f"{path}:{node.lineno}")
    return bad


def test_engine_subprocess_calls_pin_stdin():
    repo = pathlib.Path(__file__).resolve().parent.parent
    files = [repo / "crew" / "crew_hook.py", repo / "scripts" / "crew_hook.py",
             repo / "crew" / "crew_update.py", repo / "scripts" / "crew_update.py",
             repo / "scripts" / "dashboard" / "server.py"]
    bad = [b for f in files if f.exists() for b in _unpinned_subprocess_calls(f)]
    assert not bad, "subprocess call(s) inherit stdin: " + ", ".join(bad)


# --- English file/section names with French legacy names still honored ------
# New projects use HISTORY.md / HISTORY_ARCHIVE.md / TASK_CHANGELOG.md / LIFECYCLE.md and
# an "Unsorted" section; projects created earlier keep HISTORIQUE.md, HISTORIQUE_ARCHIVE.md,
# CHANGELOG_TACHES.md, CYCLE_DE_VIE.md and "À classer". Both must work, English wins if both exist.

def _drop_legacy_names(ctx):
    for n in ("HISTORIQUE.md", "HISTORIQUE_ARCHIVE.md", "CHANGELOG_TACHES.md"):
        (ctx / n).unlink(missing_ok=True)


def test_names_default_to_english_when_nothing_exists(repo):
    root, dirs, ctx = repo
    _drop_legacy_names(ctx)
    assert h.history_file() == ctx / "HISTORY.md"
    assert h.history_archive_file() == ctx / "HISTORY_ARCHIVE.md"
    assert h.changelog_file() == ctx / "TASK_CHANGELOG.md"


def test_legacy_french_names_are_kept_when_they_exist(repo):
    root, dirs, ctx = repo
    (ctx / "HISTORIQUE_ARCHIVE.md").write_text("# a\n", encoding="utf-8")
    assert h.history_file() == ctx / "HISTORIQUE.md"
    assert h.history_archive_file() == ctx / "HISTORIQUE_ARCHIVE.md"
    assert h.changelog_file() == ctx / "CHANGELOG_TACHES.md"


def test_english_name_wins_when_both_exist(repo):
    root, dirs, ctx = repo
    (ctx / "HISTORY.md").write_text("# new\n", encoding="utf-8")
    assert h.history_file() == ctx / "HISTORY.md"


def test_rotate_works_with_english_names(repo):
    root, dirs, ctx = repo
    _drop_legacy_names(ctx)
    (ctx / "HISTORY.md").write_text(
        "# History\n\n## old-task — 2025-01-10\nWhat: old.\n\n## recent-task — 2026-08-20\nWhat: recent.\n\n",
        encoding="utf-8")
    assert h.rotate_historique(datetime.datetime(2026, 8, 29)) == ["old-task"]
    assert "old-task" in (ctx / "HISTORY_ARCHIVE.md").read_text(encoding="utf-8")
    assert "old-task" not in (ctx / "HISTORY.md").read_text(encoding="utf-8")
    assert not (ctx / "HISTORIQUE_ARCHIVE.md").exists()


def test_closure_commit_includes_english_named_history(repo):
    root, dirs, ctx = repo
    _git(root, "mv", "crew/CLAUDE_CONTEXT/HISTORIQUE.md", "crew/CLAUDE_CONTEXT/HISTORY.md")
    _git(root, "mv", "crew/CLAUDE_CONTEXT/CHANGELOG_TACHES.md", "crew/CLAUDE_CONTEXT/TASK_CHANGELOG.md")
    _git(root, "commit", "-qm", "english names")
    slug = "ma-tache"
    task_file = dirs["CURRENT_TASKS"] / f"{slug}.md"
    task_file.write_text(f"# {slug}\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    task_file.unlink()
    histo = ctx / "HISTORY.md"
    histo.write_text(histo.read_text(encoding="utf-8") + f"\n## {slug}\nWhat: done.\n", encoding="utf-8")
    h.auto_commit_closure({f"{slug}.md"}, datetime.datetime(2026, 8, 22, 23, 0, 0))
    assert "crew/CLAUDE_CONTEXT/HISTORY.md" in _last_commit_files(root)


@pytest.mark.parametrize("header", ["## Unsorted", "## À classer", "### A classer"])
def test_unsorted_section_bounds_the_last_batch(header):
    text = ("## Batch A\n- `a.md`\nZone : `src/a/`\n\n" + header + "\n- `loose.md`\n")
    sections = h.slugs_by_batch_section(text)
    assert [s["slugs"] for s in sections] == [{"a.md"}]


def test_lifecycle_doc_resolves_english_then_legacy(repo):
    root, dirs, ctx = repo
    assert h.lifecycle_doc_rel() == "crew/CLAUDE_CONTEXT/LIFECYCLE.md"          # nothing yet: English default
    (ctx / "CYCLE_DE_VIE.md").write_text("x", encoding="utf-8")
    assert h.lifecycle_doc_rel() == "crew/CLAUDE_CONTEXT/CYCLE_DE_VIE.md"       # legacy project
    (ctx / "LIFECYCLE.md").write_text("x", encoding="utf-8")
    assert h.lifecycle_doc_rel() == "crew/CLAUDE_CONTEXT/LIFECYCLE.md"          # English wins


def test_mods_accept_the_same_unsorted_header_as_the_engine():
    ts = (pathlib.Path(__file__).resolve().parent.parent / "hooks" / "mods" / "shared.ts").read_text(encoding="utf-8")
    line = next(l for l in ts.splitlines() if l.startswith("const UNCLASSIFIED_HEADER_RE"))
    assert "Unsorted" in line and "classer" in line


# --- lint: deterministic checks of the crew/ data (errors block, warnings inform) ---

def _codes(items):
    return sorted((i["code"], i["task"]) for i in items)


def test_lint_clean_repo_has_no_errors_nor_warnings(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md", "a2.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _put(dirs, "TODO", "a2.md", _blocked("a1.md"))
    assert h.lint_crew() == {"errors": [], "warnings": []}


def test_lint_dependency_cycle_is_an_error(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md"), _sec("B", "lib/", "b1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("b1.md"))
    _put(dirs, "TODO", "b1.md", _blocked("a1"))
    r = h.lint_crew()
    assert [e["code"] for e in r["errors"]] == ["cycle"]  # reported once, not once per member
    assert "a1.md" in r["errors"][0]["detail"] and "b1.md" in r["errors"][0]["detail"]


def test_lint_self_dependency_is_a_warning_since_the_engine_ignores_it(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("a1.md"))
    r = h.lint_crew()
    assert r["errors"] == []
    assert _codes(r["warnings"]) == [("self_dependency", "a1.md")]


def test_lint_cycle_written_with_bare_words_is_caught_like_the_engine_reads_it(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md", "a2.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", "# T\n\nBlocked by: a2\n\n- [ ] x\n")
    _put(dirs, "TODO", "a2.md", "# T\n\nBlocked by: a1 (needs its API)\n\n- [ ] x\n")
    assert _codes(h.lint_crew()["errors"]) == [("cycle", "a1.md")]


def test_lint_unknown_blocker_is_a_warning_and_still_never_blocks(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("typo-slug.md"))
    r = h.lint_crew()
    assert r["errors"] == []
    assert _codes(r["warnings"]) == [("unknown_blocker", "a1.md")]
    assert "typo-slug.md" in r["warnings"][0]["detail"]
    assert h.next_task("S1")["task"] == "a1.md"  # _open_tasks semantics unchanged


@pytest.mark.parametrize("history_name", ["HISTORIQUE.md", "HISTORY.md"])
def test_lint_blocker_closed_in_history_is_known(repo, history_name):
    root, dirs, ctx = repo
    (ctx / "HISTORIQUE.md").unlink()
    (ctx / history_name).write_text("# History\n\n## b1 — 2026-01-02\nWhat: done.\n", encoding="utf-8")
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("b1.md"))
    assert h.lint_crew() == {"errors": [], "warnings": []}


def test_lint_blocker_struck_in_its_batch_is_known(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(
        _sec("A", "src/", "a1.md"), _sec("B", "lib/", "b1.md").replace("`b1.md`", "~~`b1.md`~~")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("b1.md"))
    assert h.lint_crew()["warnings"] == []


def test_lint_task_in_two_folders_is_an_error(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "PAUSED", "a1.md")
    r = h.lint_crew()
    assert _codes(r["errors"]) == [("duplicate", "a1.md")]
    assert "TODO" in r["errors"][0]["detail"] and "PAUSED" in r["errors"][0]["detail"]


def test_lint_current_task_without_zone_is_an_error(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text("# Batching\n\n## Batch A\n\n1. `a1.md`\n", encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md")
    assert _codes(h.lint_crew()["errors"]) == [("no_zone", "a1.md")]


def test_lint_current_task_zone_from_its_own_file_is_enough(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text("# Batching\n\n## Batch A\n\n1. `a1.md`\n", encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md", "# T\n\nZone : `src/`\n\n- [ ] x\n")
    assert h.lint_crew()["errors"] == []


def test_lint_todo_task_without_zone_is_not_an_error(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text("# Batching\n\n## Batch A\n\n1. `a1.md`\n", encoding="utf-8")
    _put(dirs, "TODO", "a1.md")
    assert h.lint_crew()["errors"] == []


def test_lint_zone_with_unquoted_paths_is_a_warning(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text("# Batching\n\n## Batch A\n\nZone : `src/`, lib/util.py\n\n1. `a1.md`\n",
                            encoding="utf-8")
    _put(dirs, "TODO", "a1.md", "# T\n\nZone : docs/guide.md\n\n- [ ] x\n")
    r = h.lint_crew()
    assert r["errors"] == []
    warned = [w for w in r["warnings"] if w["code"] == "zone_unquoted"]
    assert len(warned) == 2
    assert any("lib/util.py" in w["detail"] for w in warned) and any("docs/guide.md" in w["detail"] for w in warned)


def test_lint_task_in_unsorted_is_a_warning(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text("# Batching\n\n## Unsorted\n\n- `u1.md` — zone unknown\n", encoding="utf-8")
    _put(dirs, "TODO", "u1.md")
    assert _codes(h.lint_crew()["warnings"]) == [("unsorted", "u1.md")]


def test_lint_spec_task_without_acceptance_nor_verification_warns(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", "# T\n\n**Spec :** `docs/superpowers/specs/x.md`\n\n- [ ] x\n")
    assert _codes(h.lint_crew()["warnings"]) == [("spec_no_acceptance", "a1.md"), ("spec_no_verification", "a1.md")]


@pytest.mark.parametrize("heading", ["## Acceptance", "## Acceptation", "### acceptance criteria"])
def test_lint_spec_task_with_acceptance_and_verification_is_clean(repo, heading):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", f"# T\n\n**Spec :** `docs/x.md`\n\n{heading}\n\n- works\n\n"
                                "Verification: `pytest -q`\n\n- [ ] x\n")
    assert h.lint_crew()["warnings"] == []


def test_lint_task_without_spec_needs_no_acceptance(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md")
    assert h.lint_crew()["warnings"] == []


def test_lint_three_task_cycle_is_reported_once_from_its_smallest_slug(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "c1.md", "a1.md", "b1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("b1.md"))
    _put(dirs, "TODO", "b1.md", _blocked("c1.md"))
    _put(dirs, "TODO", "c1.md", _blocked("a1.md"))
    errs = h.lint_crew()["errors"]
    assert _codes(errs) == [("cycle", "a1.md")]
    assert "a1.md → b1.md → c1.md → a1.md" in errs[0]["detail"]


def test_task_blockers_still_drops_a_self_reference(repo):
    root, dirs, ctx = repo
    _put(dirs, "TODO", "a1.md", _blocked("a1.md", "b1.md"))
    assert h.task_blockers("a1.md") == ["b1.md"]


def test_lint_free_words_on_the_blocked_by_line_are_not_unknown_tasks(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md", "a2.md", "a3.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "a2.md", "# T\n\nBlocked by: `a1.md` (needs the API contract first)\n\n- [ ] x\n")
    _put(dirs, "TODO", "a3.md", "# T\n\nBloquée par : nothing yet, typo-slug.md\n\n- [ ] x\n")
    r = h.lint_crew()
    assert _codes(r["warnings"]) == [("unknown_blocker", "a3.md")]
    assert r["warnings"][0]["detail"].endswith("typo-slug.md")  # bare `.md` refs still count, free words do not


def test_lint_blocker_closed_in_the_history_archive_is_known(repo):
    root, dirs, ctx = repo
    (ctx / "HISTORIQUE_ARCHIVE.md").write_text("# Archive\n\n## `b1.md` — 2025-01-02\nold\n", encoding="utf-8")
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("b1.md"))
    assert h.lint_crew()["warnings"] == []


def test_lint_history_example_inside_a_comment_is_not_a_closed_task(repo):
    root, dirs, ctx = repo
    (ctx / "HISTORIQUE.md").write_text("# History\n\n<!--\n## b1 — 2026-01-02\nexample\n-->\n", encoding="utf-8")
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _blocked("b1.md"))
    assert _codes(h.lint_crew()["warnings"]) == [("unknown_blocker", "a1.md")]


def test_lint_without_batch_file_does_not_crash(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.unlink()
    _put(dirs, "CURRENT_TASKS", "a1.md", "# T\n\nZone : `src/`\n\n- [ ] x\n")
    assert h.lint_crew() == {"errors": [], "warnings": []}


def test_lint_struck_or_batched_unsorted_lines_are_not_warned(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")) +
                            "\n## Unsorted\n\n- ~~`u1.md`~~ closed\n- `a1.md` (moved to A)\n- `gone.md`\n",
                            encoding="utf-8")
    _put(dirs, "TODO", "u1.md")  # struck: closed from Unsorted
    _put(dirs, "TODO", "a1.md")
    assert [w for w in h.lint_crew()["warnings"] if w["code"] == "unsorted"] == []


@pytest.mark.parametrize("prose", ["e.g. the CLI", "and/or docs", "(Next.js app)", "i.e. backend", "(client/server)",
                                   "N/A", "since v1.5.0", "see https://example.com/doc", "ASP.NET", "<files/modules>"])
def test_lint_zone_prose_is_not_an_unquoted_path(repo, prose):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(f"# Batching\n\n## Batch A\n\nZone : `src/` {prose}\n\n1. `a1.md`\n", encoding="utf-8")
    _put(dirs, "TODO", "a1.md")
    assert h.lint_crew()["warnings"] == []


@pytest.mark.parametrize("path", ["lib/util.py", "src/", "a/b/c", "README.md"])
def test_lint_zone_real_unquoted_paths_are_still_flagged(repo, path):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(f"# Batching\n\n## Batch A\n\nZone : `x/`, {path}\n\n1. `a1.md`\n", encoding="utf-8")
    _put(dirs, "TODO", "a1.md")
    assert [w["code"] for w in h.lint_crew()["warnings"]] == ["zone_unquoted"]


@pytest.mark.parametrize("line", ["Spec: none", "**Spec :** —", "- Spec : n/a"])
def test_lint_empty_spec_line_needs_no_acceptance(repo, line):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", f"# T\n\n{line}\n\n- [ ] x\n")
    assert h.lint_crew()["warnings"] == []


def test_lint_bulleted_spec_line_is_recognised(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", "# T\n\n- **Spec:** `docs/x.md`\n\n- [ ] x\n")
    assert [w["code"] for w in h.lint_crew()["warnings"]] == ["spec_no_acceptance", "spec_no_verification"]


def test_lint_duplicate_reads_the_in_progress_copy_for_the_zone(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text("# Batching\n\n## Batch A\n\n1. `a1.md`\n", encoding="utf-8")
    _put(dirs, "TODO", "a1.md")                                   # stale backlog copy, no zone
    _put(dirs, "CURRENT_TASKS", "a1.md", "# T\n\nZone : `src/`\n\n- [ ] x\n")
    assert _codes(h.lint_crew()["errors"]) == [("duplicate", "a1.md")]  # no extra no_zone


def test_main_lint_cli_exits_1_on_errors_and_0_otherwise(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "PAUSED", "a1.md")
    monkeypatch.setattr(sys, "argv", ["crew_hook.py", "lint"])
    with pytest.raises(SystemExit) as exc:
        h.main()
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "duplicate"
    (dirs["PAUSED"] / "a1.md").unlink()
    h.main()  # no error -> returns normally (exit 0)
    assert json.loads(capsys.readouterr().out) == {"errors": [], "warnings": []}


# --- draft tasks (spec hook output): never started until the marker is removed ---

_DRAFT = "# T\n\n**Status:** 📝 draft (spec generated on 22/11/2026)\n\n- [ ] x\n"


def test_next_task_refuses_a_draft_todo_and_starts_the_next_one(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md", "a2.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _DRAFT)
    _put(dirs, "TODO", "a2.md")
    r = h.next_task("S1")
    assert (r["action"], r["task"]) == ("start", "a2.md")
    assert {"slug": "a1.md", "reason": h.DRAFT_REASON} in r["skipped"]


def test_next_task_unbatched_draft_is_not_sent_to_classification(repo):
    """A draft is skipped for its marker, not routed to the manager: classifying it would not make it startable."""
    root, dirs, ctx = repo
    _put(dirs, "TODO", "d.md", _DRAFT)
    r = h.next_task("S1")
    assert r["action"] == "none" and r["unclassified"] == []
    assert {"slug": "d.md", "reason": h.DRAFT_REASON} in r["skipped"]


def test_next_task_does_not_resume_a_draft_in_current_tasks(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md", _DRAFT)
    r = h.next_task("S1")
    assert r["action"] == "none"
    assert {"slug": "a1.md", "reason": h.DRAFT_REASON} in r["skipped"]


def test_next_task_draft_in_progress_keeps_its_batch_active(repo):
    """Conservative on purpose: someone may be editing the draft; lint reports it as an error."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md", "a2.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md", _DRAFT)
    _put(dirs, "TODO", "a2.md")
    r = h.next_task("S1")
    assert r["action"] == "none"
    assert {"slug": "a2.md", "reason": "active batch: Batch A"} in r["skipped"]


def test_next_task_ignored_draft_is_listed_once_as_ignored(repo, monkeypatch):
    root, dirs, ctx = repo
    _put(dirs, "TODO", "d.md", _DRAFT)
    monkeypatch.setattr(h, "_read_ignored", lambda: {"d.md": "bob"})
    r = h.next_task("S1")
    assert [s for s in r["skipped"] if s["slug"] == "d.md"] == [{"slug": "d.md", "reason": "ignored locally (task of bob)"}]


def test_count_never_offers_a_draft_only_batch_as_launchable(repo):
    """Same rule as next_task: /crew-count and /crew-start must agree on drafts."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md"), _sec("B", "lib/", "b1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", _DRAFT)
    _put(dirs, "TODO", "b1.md")
    assert [b["name"] for b in h.count_batches()["launchable"]] == ["Batch B"]


@pytest.mark.parametrize("line", ["**Status:** 📝 draft", "**Status:** 📝\ufe0f draft", "**Status :** 📝 Draft (spec)", "Status: 📝 draft",
                                  "- **Statut :** 📝 draft"])
def test_is_draft_reads_the_explicit_marker(line):
    assert h._is_draft(f"# T\n\n{line}\n")


@pytest.mark.parametrize("text", [
    "# T\n\n**Status:** 🟡 in progress\n",
    "# T\n\nThis task is a draft of the old plan.\n",          # prose, not the marker
    "# T\n\n**Status:** 📝 drafted earlier, now ready\n",
    "# T\n\n- [ ] remove the `**Status:** 📝 draft` line\n",  # quoted inside an action
])
def test_is_draft_ignores_anything_but_the_marker_line(text):
    assert not h._is_draft(text)


def test_legacy_task_without_acceptance_nor_verification_stays_startable(repo):
    """Anti-regression: only the explicit draft marker blocks; missing metadata alone never does."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", "# T\n\n**Spec :** `docs/x.md`\n\n- [ ] x\n")
    r = h.next_task("S1")
    assert (r["action"], r["task"]) == ("start", "a1.md")


def test_lint_draft_in_current_tasks_is_an_error(repo):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "a1.md", _DRAFT)
    r = h.lint_crew()
    assert _codes(r["errors"]) == [("draft_in_progress", "a1.md")]
    assert ("draft", "a1.md") not in _codes(r["warnings"])


@pytest.mark.parametrize("folder", ["TODO", "PAUSED"])
def test_lint_draft_not_in_progress_is_a_warning(repo, folder):
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/", "a1.md")), encoding="utf-8")
    _put(dirs, folder, "a1.md", _DRAFT)
    r = h.lint_crew()
    assert r["errors"] == [] and _codes(r["warnings"]) == [("draft", "a1.md")]


# --- ROOT anchoring (crew/ copy is the one /crew-update ships to legacy projects) ---

def test_root_is_resolved_from_project_dir_at_import(tmp_path):
    """CLAUDE_PROJECT_DIR in a subfolder of a git repo -> ROOT is the git root."""
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "backend"
    sub.mkdir()
    out = subprocess.run([sys.executable, "-c", "import crew_hook as h; print(h.ROOT)"],
                         cwd=str(pathlib.Path(__file__).resolve().parent),
                         env={**os.environ, "CLAUDE_PROJECT_DIR": str(sub)},
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True)
    assert pathlib.Path(out.stdout.strip()) == tmp_path


def test_project_root_stops_at_crew_project_below_the_git_root(tmp_path):
    """Monorepo: git at repo/, crew project in repo/app/ -> ROOT is repo/app, not repo/."""
    (tmp_path / ".git").mkdir()
    app = tmp_path / "app"
    (app / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    (app / "backend").mkdir()
    assert h._project_root(app / "backend") == app
    assert h._project_root(app) == app
    assert h._project_root(tmp_path / "other") == tmp_path


def test_project_root_ignores_a_phantom_crew_in_a_subfolder(tmp_path):
    """A leftover backend/crew/CLAUDE_CONTEXT (old phantom bug) must not capture ROOT:
    the outermost crew project up to the git root wins."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    (tmp_path / "backend" / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    assert h._project_root(tmp_path / "backend") == tmp_path
    assert h._project_root(tmp_path / "backend" / "src") == tmp_path


# --- new-task-state: the state /crew-new-task step 1 injects at skill load ----

def test_new_task_state_lists_slugs_team_flag_and_count(repo):
    root, dirs, ctx = repo
    _put(dirs, "TODO", "a.md")
    for skip in ("INDEX.md", "README.md", "_template.md"):  # same filter as count/next-task
        (dirs["TODO"] / skip).write_text("x\n", encoding="utf-8")
    _put(dirs, "CURRENT_TASKS", "b.md")
    r = h.new_task_state()
    assert r["tasks"] == {"TODO": ["a.md"], "CURRENT_TASKS": ["b.md"], "PAUSED": []}
    assert r["remote_claims"] is False
    assert "launchable_count" in r["count"]


def test_new_task_state_reports_team_mode(repo):
    root, dirs, ctx = repo
    (ctx / h.CLAIMS_CONFIG).write_text("remote_claims : true\n", encoding="utf-8")
    assert h.new_task_state()["remote_claims"] is True


def test_new_task_state_keeps_the_lists_when_count_fails(repo, monkeypatch):
    root, dirs, ctx = repo
    _put(dirs, "TODO", "a.md")

    def boom():
        raise RuntimeError("bad batch file")
    monkeypatch.setattr(h, "count_batches", boom)
    r = h.new_task_state()
    assert r["tasks"]["TODO"] == ["a.md"]
    assert r["count"] == {"error": "RuntimeError: bad batch file"}


# --- close <slug> --phase pre: deterministic pre-closure facts (crew-close-task steps 2-4) ---

def _close_setup(repo, body="# T\nZone : `src/a/`\n- [x] done\n", slug="t.md", branch=True):
    """Task in CURRENT_TASKS, `main` committed, work done on a feature branch."""
    root, dirs, ctx = repo
    _git(root, "branch", "-M", "main")
    _put(dirs, "CURRENT_TASKS", slug, body)
    if branch:
        _git(root, "checkout", "-qb", "feat")
    return root


def _wr(root, rel, n, commit=False):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(f"line {i}\n" for i in range(n)), encoding="utf-8")
    if commit:
        _git(root, "add", "--", rel)
        _git(root, "commit", "-qm", f"add {rel}")


def test_close_pre_lists_unticked_actions(repo):
    root = _close_setup(repo, body="# T\nZone : `src/a/`\n- [x] one\n- [ ] two\n  - [ ] three\n")
    r = h.close_pre("t.md")
    assert r["ok"] and r["unticked"] == ["two", "three"]


def test_close_pre_accepts_slug_without_extension_and_unknown_task_errors(repo):
    _close_setup(repo)
    assert h.close_pre("t")["ok"]
    r = h.close_pre("nope")
    assert r["ok"] is False and "nope" in r["error"]


@pytest.mark.parametrize("n,size", [(0, "quick"), (49, "quick"), (50, "standard"), (400, "standard"), (401, "deep")])
def test_close_pre_size_boundaries(repo, n, size):
    root = _close_setup(repo)
    if n:
        _wr(root, "src/a/mod.py", n)
    r = h.close_pre("t.md")
    assert (r["size"], r["code_lines"]) == (size, n)


def test_close_pre_docs_and_tests_do_not_count(repo):
    root = _close_setup(repo)
    _wr(root, "src/a/mod.py", 10)
    _wr(root, "docs/guide.md", 500)
    _wr(root, "README.md", 500)
    _wr(root, "src/a/test_mod.py", 500)
    _wr(root, "web/app.test.ts", 500)
    _wr(root, "tests/helper.py", 500)
    r = h.close_pre("t.md")
    assert (r["size"], r["code_lines"]) == ("quick", 10)


def test_close_pre_prompt_markdown_counts_and_forces_standard(repo):
    root = _close_setup(repo)
    for rel in ("skills/x/SKILL.md", "agents/p.md", ".claude/skills/x/SKILL.md", "crew/CLAUDE_CONTEXT/RULES.md", "CLAUDE.md"):
        _wr(root, rel, 3)
    r = h.close_pre("t.md")
    assert r["code_lines"] == 15 and r["size"] == "standard"
    assert any("prompt" in x for x in r["reasons"])


@pytest.mark.parametrize("rel", [
    "hooks/register.ts", "scripts/x.py", "crew/crew_hook.py", ".github/workflows/ci.yml", ".claude/settings.json",
    "src/auth/login.py", "db/migrations/001.sql", "src/payment/charge.py", "src/secrets.py"])
def test_close_pre_sensitive_path_forces_deep(repo, rel):
    root = _close_setup(repo)
    _wr(root, rel, 2)
    r = h.close_pre("t.md")
    assert r["size"] == "deep" and any("sensitive" in x for x in r["reasons"])


def test_close_pre_dependency_manifest_forces_standard(repo):
    root = _close_setup(repo)
    _wr(root, "package.json", 2)
    assert h.close_pre("t.md")["size"] == "standard"


def test_close_pre_counts_committed_and_untracked_work(repo):
    root = _close_setup(repo)
    _wr(root, "src/a/one.py", 30, commit=True)   # committed on the branch
    _wr(root, "src/a/two.py", 30)                # untracked
    assert h.close_pre("t.md")["code_lines"] == 60


def test_close_pre_zone_cross_check(repo):
    root = _close_setup(repo)
    _wr(root, "src/a/x.py", 2)
    _wr(root, "src/b/y.py", 2)
    _wr(root, "crew/CLAUDE_CONTEXT/HISTORY.md", 2)  # bookkeeping: neither in nor out
    r = h.close_pre("t.md")
    assert r["files_in_zone"] == ["src/a/x.py"] and r["files_outside_zone"] == ["src/b/y.py"]


def test_close_pre_zone_falls_back_to_batch_section(repo):
    root, dirs, ctx = repo
    _close_setup(repo, body="# T\n- [x] done\n")
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "t.md")), encoding="utf-8")
    _wr(root, "src/a/x.py", 2)
    _wr(root, "src/b/y.py", 2)
    r = h.close_pre("t.md")
    assert r["files_in_zone"] == ["src/a/x.py"] and r["files_outside_zone"] == ["src/b/y.py"]


def test_close_pre_no_zone_declared_reports_nothing_outside(repo):
    root = _close_setup(repo, body="# T\n- [x] done\n")
    _wr(root, "src/b/y.py", 2)
    r = h.close_pre("t.md")
    assert r["zone"] == [] and r["files_outside_zone"] == []


def test_close_pre_no_git_base_falls_back_to_head(repo):
    root = _close_setup(repo, branch=False)
    _git(root, "branch", "-M", "trunk")  # neither main nor master
    _wr(root, "src/a/x.py", 60)
    r = h.close_pre("t.md")
    assert r["base"] is None and r["size"] == "standard" and r["code_lines"] == 60
    assert any("no-base" in x for x in r["reasons"])


def test_close_pre_not_a_git_repo_is_standard_floor(repo, monkeypatch, tmp_path_factory):
    _close_setup(repo)
    monkeypatch.setattr(h, "ROOT", tmp_path_factory.mktemp("nogit"))  # outside the fixture's repo
    monkeypatch.setattr(h, "MAIN_ROOT", repo[0])
    r = h.close_pre("t.md")
    assert r["size"] == "standard" and any("no-git" in x for x in r["reasons"])


def test_close_pre_is_deterministic_and_readonly(repo):
    root = _close_setup(repo)
    _wr(root, "src/a/x.py", 70)
    before = _git(root, "status", "--porcelain").stdout
    assert h.close_pre("t.md") == h.close_pre("t.md")
    assert _git(root, "status", "--porcelain").stdout == before


def test_reviewer_agent_resolution(repo, tmp_path):
    root = repo[0]
    assert h._reviewer_agent(root, None) == "general-purpose"
    plugin = tmp_path / "plugin_agents"
    plugin.mkdir()
    (plugin / "reviewer.md").write_text("x", encoding="utf-8")
    assert h._reviewer_agent(root, plugin) == "crew-mates:reviewer"
    (root / ".claude" / "agents").mkdir(parents=True)
    (root / ".claude" / "agents" / "reviewer.md").write_text("x", encoding="utf-8")
    assert h._reviewer_agent(root, plugin) == "reviewer"  # the project's own copy wins


def test_close_pre_base_override_ignores_earlier_commits_of_the_branch(repo):
    root = _close_setup(repo)
    _wr(root, "src/a/earlier.py", 300, commit=True)   # an earlier task of the same batch branch
    mark = _git(root, "rev-parse", "HEAD").stdout.strip()
    _wr(root, "src/a/mine.py", 5)
    assert h.close_pre("t.md")["code_lines"] == 305
    r = h.close_pre("t.md", base="HEAD")
    assert (r["code_lines"], r["size"], r["base"]) == (5, "quick", mark)
    assert h.close_pre("t.md", base="no-such-ref")["ok"] is False


def test_close_pre_review_regressions(repo):
    root = _close_setup(repo)
    for rel in ("docs/author.md", "src/authors/readme.txt", "docs/guide-auth.md", "tests/test_auth.py"):
        assert not h._is_sensitive(rel) or h._close_kind(rel) in ("doc", "test"), rel
    assert h._close_kind("package-lock.json") == "other" and h._close_kind("LICENSE") == "other"
    assert h._close_kind("plugins/x/skills/y/SKILL.md") == "prompt"
    _wr(root, "src/author/x.py", 2)
    assert h.close_pre("t.md")["size"] == "quick"          # 'author' is not 'auth'
    _wr(root, "docs/guide-auth.md", 2)
    _wr(root, "src/oauth/x.py", 2)
    assert h.close_pre("t.md")["size"] == "deep"           # a real auth path still is
    _wr(root, "src/caf\u00e9.py", 3)
    assert "src/caf\u00e9.py" in h.close_pre("t.md")["files_outside_zone"]  # unquoted non-ASCII path


def test_close_pre_work_committed_on_base_branch_is_flagged_not_lowered_silently(repo):
    root = _close_setup(repo, branch=False)
    _wr(root, "src/a/x.py", 200, commit=True)
    r = h.close_pre("t.md")
    assert any("base == HEAD" in x for x in r["reasons"])


def test_close_pre_base_errors(repo, monkeypatch, tmp_path_factory):
    _close_setup(repo)
    assert h.close_pre("t.md", base="--output=x")["ok"] is False
    monkeypatch.setattr(h, "ROOT", tmp_path_factory.mktemp("nogit"))
    assert h.close_pre("t.md", base="HEAD")["ok"] is False


def test_main_close_cli_accepts_base(repo, monkeypatch, capsys):
    root = _close_setup(repo)
    _wr(root, "src/a/earlier.py", 300, commit=True)
    monkeypatch.setattr(sys, "argv", ["crew_hook.py", "close", "t.md", "--phase", "pre", "--base", "HEAD"])
    h.main()
    assert json.loads(capsys.readouterr().out)["code_lines"] == 0


def test_main_close_cli_prints_json(repo, monkeypatch, capsys):
    root = _close_setup(repo)
    _wr(root, "src/a/x.py", 2)
    monkeypatch.setattr(sys, "argv", ["crew_hook.py", "close", "t.md", "--phase", "pre"])
    h.main()
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["size"] == "quick"


def test_main_close_cli_requires_phase_pre(repo, monkeypatch, capsys):
    _close_setup(repo)
    monkeypatch.setattr(sys, "argv", ["crew_hook.py", "close", "t.md"])
    h.main()
    assert json.loads(capsys.readouterr().out)["ok"] is False


# --- finalize_closure: strike the batch line + release the claim (no model step) ---

_BATCH_TXT = (
    "# Batching\n\n## Batch A\nZone : `x/`\n1. `my-task.md`\n2. `other-task.md`\n\n"
    "## Unsorted\n- `loose.md` — to sort\n"
)


def _batch(root):
    return (root / "crew" / "CLAUDE_BATCH.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("heading", [None, "2026-12-23 — my-task (batch « x »)"])
def test_finalize_closure_strikes_batch_line_when_history_entry(repo, heading):
    root, dirs, ctx = repo
    (root / "crew" / "CLAUDE_BATCH.md").write_text(_BATCH_TXT, encoding="utf-8")
    _simulate_closure(root, dirs, ctx, "my-task", heading)
    assert h.finalize_closure({"my-task.md"}) == ["my-task"]
    txt = _batch(root)
    assert "1. ~~`my-task.md`~~" in txt
    assert "2. `other-task.md`" in txt, "other lines untouched"


def test_finalize_closure_strikes_unsorted_line_keeping_trailing_text(repo):
    root, dirs, ctx = repo
    (root / "crew" / "CLAUDE_BATCH.md").write_text(_BATCH_TXT, encoding="utf-8")
    _simulate_closure(root, dirs, ctx, "loose")
    h.finalize_closure({"loose.md"})
    assert "- ~~`loose.md`~~ — to sort" in _batch(root)


def test_finalize_closure_is_idempotent(repo):
    root, dirs, ctx = repo
    (root / "crew" / "CLAUDE_BATCH.md").write_text(_BATCH_TXT, encoding="utf-8")
    _simulate_closure(root, dirs, ctx, "my-task")
    h.finalize_closure({"my-task.md"})
    once = _batch(root)
    h.finalize_closure({"my-task.md"})
    assert _batch(root) == once and "~~~~" not in once


def test_finalize_closure_without_history_entry_strikes_nothing(repo):
    root, dirs, ctx = repo
    (root / "crew" / "CLAUDE_BATCH.md").write_text(_BATCH_TXT, encoding="utf-8")
    task = dirs["CURRENT_TASKS"] / "my-task.md"
    task.write_text("# t\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    task.unlink()  # file deleted by hand, no HISTORY entry
    assert h.finalize_closure({"my-task.md"}) == []
    assert _batch(root) == _BATCH_TXT


@pytest.mark.parametrize("enabled", [True, False])
def test_finalize_closure_releases_claim_only_when_enabled(repo, monkeypatch, enabled):
    root, dirs, ctx = repo
    (root / "crew" / "CLAUDE_BATCH.md").write_text(_BATCH_TXT, encoding="utf-8")
    _simulate_closure(root, dirs, ctx, "my-task")
    calls = []
    monkeypatch.setattr(h, "claims_enabled", lambda: enabled)
    monkeypatch.setattr(h, "claims_release", lambda slug, done=False: calls.append((slug, done)) or {"ok": True})
    h.finalize_closure({"my-task.md"})
    assert calls == ([("my-task.md", True)] if enabled else [])


def test_finalize_closure_claim_failure_is_non_blocking(repo, monkeypatch):
    root, dirs, ctx = repo
    (root / "crew" / "CLAUDE_BATCH.md").write_text(_BATCH_TXT, encoding="utf-8")
    _simulate_closure(root, dirs, ctx, "my-task")
    def boom(*a, **k):
        raise RuntimeError("offline")
    monkeypatch.setattr(h, "claims_enabled", lambda: True)
    monkeypatch.setattr(h, "claims_release", boom)
    assert h.finalize_closure({"my-task.md"}) == ["my-task"]
    assert "~~`my-task.md`~~" in _batch(root)


def test_strike_batch_lines_edge_cases():
    txt = ("1. `crew/TODO/a.md`\n2. ~~`b.md`~~\n3. `data.md`\n- `a.b.md`\n- `a.md`\n")
    out = h.strike_batch_lines(txt, ["a", "b", "a.b"])
    assert "1. ~~`crew/TODO/a.md`~~" in out
    assert "~~~~" not in out and out.count("~~`b.md`~~") == 1
    assert "3. `data.md`" in out, "suffix slug must not match"
    assert "- ~~`a.b.md`~~" in out and "- ~~`a.md`~~" in out
    assert h.strike_batch_lines(out, ["a", "b", "a.b"]) == out
    assert h.strike_batch_lines("1. `a.md`\r\n", ["a"]) == "1. ~~`a.md`~~\r\n"


@pytest.mark.parametrize("ignored, heading", [
    (True, "my-task — 2026-12-23"), (False, "my-task — 2026-12-23"), (True, "2026-12-23 — my-task (batch « x »)")])
def test_finalize_closure_reads_a_history_that_git_does_not_follow(repo, monkeypatch, ignored, heading):
    root, dirs, ctx = repo
    released = []
    monkeypatch.setattr(h, "claims_enabled", lambda: True)
    monkeypatch.setattr(h, "claims_release", lambda slug, done=False: released.append((slug, done)) or {"ok": True})
    (root / "crew" / "CLAUDE_BATCH.md").write_text(_BATCH_TXT, encoding="utf-8")
    _git(root, "rm", "-q", "--cached", "crew/CLAUDE_CONTEXT/HISTORIQUE.md")
    if ignored:
        with open(root / ".gitignore", "a", encoding="utf-8") as f:
            f.write("\ncrew/CLAUDE_CONTEXT/HISTORIQUE.md\n")
        _git(root, "add", ".gitignore")
    _git(root, "commit", "-qm", "history is local")
    with open(ctx / "HISTORIQUE.md", "a", encoding="utf-8") as f:
        f.write(f"## {heading}\nWhat: see `other-task`.\n")
    head = _git(root, "rev-parse", "HEAD").stdout
    h.auto_commit_closure({"my-task.md"}, datetime.datetime.now())
    assert _git(root, "rev-parse", "HEAD").stdout == head, "a history kept out of Git means no closure commit"
    assert h.finalize_closure({"my-task.md", "other-task.md"}) == ["my-task"]
    assert "1. ~~`my-task.md`~~" in _batch(root) and "2. `other-task.md`" in _batch(root)
    assert released == [("my-task.md", True)]


def test_closed_slugs_ignores_slug_only_in_diff_header(repo):
    root, dirs, ctx = repo
    task = dirs["CURRENT_TASKS"] / "crew.md"
    task.write_text("# t\n", encoding="utf-8")
    _git(root, "add", "-A"); _git(root, "commit", "-qm", "seed crew")
    _simulate_closure(root, dirs, ctx, "my-task")
    task.unlink()  # `crew` deleted by hand; the word only appears in the diff header path
    assert h.closed_slugs_with_history({"my-task.md", "crew.md"}) == ["my-task"]


# --- start <task>: claim + worktree + move in one call --------------

@pytest.fixture
def startrepo(repo):
    root, dirs, ctx = repo
    _git(root, "branch", "-M", "main")
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md", "a2.md"), _sec("B", "src/b/", "b1.md"),
                                      _sec("C", "src/", "c1.md")), encoding="utf-8")
    return root, dirs, ctx


def _locked_tasks(ctx):
    data = json.loads((ctx / "crew_lock.json").read_text(encoding="utf-8"))
    return {sid: i["tasks"] for sid, i in data["sessions"].items()}


def test_start_moves_task_locks_and_creates_worktree(startrepo):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    r = h.start_task("a1.md", "S1")
    assert r["ok"] and r["action"] == "start" and r["branch"] == "crew/batch-a"
    assert r["rename_hint"] == "/rename a1" and r["claimed"] is False and r["warnings"] == []
    assert not (dirs["TODO"] / "a1.md").exists() and (dirs["CURRENT_TASKS"] / "a1.md").exists()
    assert pathlib.Path(r["worktree"]).is_dir() and not r["worktree_reused"]
    assert _locked_tasks(ctx) == {"S1": ["a1.md"]}


def test_start_tracked_task_uses_git_mv_in_the_worktree(startrepo):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    r = h.start_task("a1.md", "S1")
    wt = pathlib.Path(r["worktree"])
    assert r["ok"] and (wt / "crew" / "CURRENT_TASKS" / "a1.md").is_file()
    assert not (wt / "crew" / "TODO" / "a1.md").exists()


def test_start_refused_when_task_locked_by_other_session(startrepo):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _lock(ctx, "OTHER", ["a1.md"])
    r = h.start_task("a1.md", "S1")
    assert not r["ok"] and "Live lock" in r["reason"]
    assert (dirs["TODO"] / "a1.md").exists() and _locked_tasks(ctx) == {"OTHER": ["a1.md"]}


def test_start_refused_on_zone_overlap_with_other_active_batch_before_any_git_write(startrepo):
    root, dirs, ctx = startrepo
    _put(dirs, "CURRENT_TASKS", "c1.md")
    _lock(ctx, "OTHER", ["c1.md"])  # batch C holds `src/`, overlapping batch B's `src/b/`
    _put(dirs, "TODO", "b1.md")
    r = h.start_task("b1.md", "S1")
    assert not r["ok"] and "Zone collision" in r["reason"]
    assert (dirs["TODO"] / "b1.md").exists()
    assert _git(root, "worktree", "list").stdout.count("\n") == 1  # no worktree created
    assert "S1" not in _locked_tasks(ctx)


def test_start_refused_when_a_batch_neighbour_is_locked_elsewhere(startrepo):
    root, dirs, ctx = startrepo
    _put(dirs, "CURRENT_TASKS", "a1.md")
    _put(dirs, "TODO", "a2.md")
    _lock(ctx, "OTHER", ["a1.md"])
    r = h.start_task("a2.md", "S1")
    assert not r["ok"] and "collision" in r["reason"].lower()


def test_resume_does_not_move_and_reuses_the_worktree(startrepo):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    first = h.start_task("a1.md", "S1")
    r = h.start_task("a1.md", "S1")
    assert r["ok"] and r["action"] == "resume" and r["rename_hint"] is None
    assert r["worktree_reused"] and pathlib.Path(r["worktree"]) == pathlib.Path(first["worktree"])
    assert (dirs["CURRENT_TASKS"] / "a1.md").exists()


def test_start_unknown_or_unbatched_task_is_refused(startrepo):
    root, dirs, ctx = startrepo
    assert not h.start_task("nope.md", "S1")["ok"]
    _put(dirs, "TODO", "orphan.md")
    r = h.start_task("orphan.md", "S1")
    assert not r["ok"] and "no batch" in r["reason"]


def test_start_claims_on_records_the_claim(startrepo, monkeypatch):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    seen = {}
    monkeypatch.setattr(h, "claims_enabled", lambda: True)
    monkeypatch.setattr(h, "claims_remote_view", lambda: (None, {}, []))
    monkeypatch.setattr(h, "claims_claim", lambda *a: seen.update(args=a) or {"ok": True})
    r = h.start_task("a1.md", "S1")
    assert r["ok"] and r["claimed"] is True
    assert seen["args"][0] == "a1.md" and seen["args"][4] == "crew/batch-a"


def test_start_claim_refused_rolls_back_lock_and_move(startrepo, monkeypatch):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    monkeypatch.setattr(h, "claims_enabled", lambda: True)
    monkeypatch.setattr(h, "claims_remote_view", lambda: (None, {}, []))
    monkeypatch.setattr(h, "claims_claim", lambda *a: {"ok": False, "reason": "already taken by Bob"})
    r = h.start_task("a1.md", "S1")
    assert not r["ok"] and "Bob" in r["reason"]
    assert (dirs["TODO"] / "a1.md").exists() and "S1" not in _locked_tasks(ctx)


def test_start_claim_offline_is_a_non_blocking_warning(startrepo, monkeypatch):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    monkeypatch.setattr(h, "claims_enabled", lambda: True)
    monkeypatch.setattr(h, "claims_remote_view", lambda: (None, {}, []))
    monkeypatch.setattr(h, "claims_claim", lambda *a: {"ok": True, "offline": True})
    r = h.start_task("a1.md", "S1")
    assert r["ok"] and r["claimed"] is False and r["warnings"]


def test_start_materializes_a_remote_only_todo(startrepo, monkeypatch):
    root, dirs, ctx = startrepo
    monkeypatch.setattr(h, "claims_enabled", lambda: True)
    monkeypatch.setattr(h, "claims_remote_view", lambda: (None, {}, [{"slug": "a1.md"}]))
    monkeypatch.setattr(h, "claims_materialize", lambda s: (_put(dirs, "TODO", s) or {"ok": True}))
    monkeypatch.setattr(h, "claims_claim", lambda *a: {"ok": True})
    r = h.start_task("a1.md", "S1")
    assert r["ok"] and (dirs["CURRENT_TASKS"] / "a1.md").exists()


def test_main_start_cli_prints_json_and_exits_1_on_refusal(startrepo, monkeypatch, capsys):
    root, dirs, ctx = startrepo
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "S1")
    monkeypatch.setattr(sys, "argv", ["crew_hook.py", "start", "missing.md"])
    with pytest.raises(SystemExit) as e:
        h.main()
    assert e.value.code == 1 and json.loads(capsys.readouterr().out)["ok"] is False


def test_start_move_failure_rolls_back_lock_claim_and_new_worktree(startrepo, monkeypatch, released):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    monkeypatch.setattr(h, "_move_task_file", lambda s, w: "boom")
    r = h.start_task("a1.md", "S1")
    assert not r["ok"] and r["reason"] == "boom"
    assert released == ["a1.md"] and "S1" not in _locked_tasks(ctx)
    assert _git(root, "worktree", "list").stdout.count("\n") == 1  # created worktree removed
    assert (dirs["TODO"] / "a1.md").exists()


def test_start_undoes_everything_when_the_move_takes_too_long(startrepo, monkeypatch):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    run = subprocess.run

    def slow(cmd, **options):
        done = run(cmd, **options)  # stopped too late to have done nothing
        if cmd[:2] == ["git", "mv"]:
            raise subprocess.TimeoutExpired(cmd, 120)
        return done
    monkeypatch.setattr(subprocess, "run", slow)
    r = h.start_task("a1.md", "S1")
    assert not r["ok"] and "timed out" in r["reason"] and _locked_tasks(ctx) == {}
    assert _git(root, "worktree", "list").stdout.count("\n") == 1 and not _git(root, "branch", "--list", "crew/*").stdout
    assert (dirs["TODO"] / "a1.md").is_file()


@pytest.mark.parametrize("cause", ["git too slow", "failing hook", "parallel start"])
def test_a_worktree_add_that_fails_leaves_the_worktree_to_the_next_start(startrepo, monkeypatch, cause):
    """Nothing tells whose worktree it is: never removed."""
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    if cause == "failing hook":  # Git then fails with everything done
        hook = root / ".git" / "hooks" / "post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
    work, run = root.parent / f"{root.name}-batch-a" / "work.txt", subprocess.run

    def add(cmd, **options):
        if cmd[:3] != ["git", "worktree", "add"]:
            return run(cmd, **options)
        done = run(cmd, **options)
        work.write_text("not committed", encoding="utf-8")
        if cause == "git too slow":
            raise subprocess.TimeoutExpired(cmd, 120)
        return run(cmd, **options) if cause == "parallel start" else done
    monkeypatch.setattr(subprocess, "run", add)
    r = h.start_task("a1.md", "S1")
    assert not r["ok"] and "git worktree add failed" in r["reason"] and _locked_tasks(ctx) == {}
    assert work.read_text(encoding="utf-8") == "not committed"
    r = h.start_task("a1.md", "S1")
    assert r["ok"] and r["worktree_reused"] and work.is_file()


def _during(monkeypatch, name, other):
    """Runs `other` once, just before the first call of `h.<name>`: a parallel start at a fixed point."""
    real, results = getattr(h, name), []

    def step(*args):
        if not results:
            results.append(None)
            results[0] = other()
        return real(*args)
    monkeypatch.setattr(h, name, step)
    return results


def refuse_accesses(monkeypatch, constant):
    """Accesses to the file `h.<constant>` that Windows is going to refuse: `left["read"] = 1`, or `ALWAYS`."""
    left = {"read": 0, "write": 0, "replace": 0}
    read_text, write_text, replace = pathlib.Path.read_text, pathlib.Path.write_text, os.replace

    def refuse(what, path):
        file = getattr(h, constant)
        if left[what] and pathlib.Path(path) in (file, file.with_name(file.name + ".tmp")):
            left[what] -= 1
            raise PermissionError(13, "in use")
    monkeypatch.setattr(pathlib.Path, "read_text", lambda self, *a, **k: refuse("read", self) or read_text(self, *a, **k))
    monkeypatch.setattr(pathlib.Path, "write_text", lambda self, *a, **k: refuse("write", self) or write_text(self, *a, **k))
    monkeypatch.setattr(os, "replace", lambda src, dst: refuse("replace", dst) or replace(src, dst))
    monkeypatch.setattr(h, "SHARED_IO_WAIT_SEC", 0.1)
    return left


@pytest.fixture
def refused(monkeypatch):
    return refuse_accesses(monkeypatch, "LOCKS_FILE")


ALWAYS = 10 ** 6


@pytest.fixture
def released(monkeypatch):
    """Remote claims on; the tasks whose claim was released."""
    slugs = []
    monkeypatch.setattr(h, "claims_enabled", lambda: True)
    monkeypatch.setattr(h, "claims_claim", lambda *a: {"ok": True})
    monkeypatch.setattr(h, "claims_release", lambda s, done=False: slugs.append(s) or {"ok": True})
    return slugs


@pytest.mark.parametrize("step, reason", [("_git_run", "git worktree add failed"), ("_move_task_file", "move failed")])
def test_a_start_that_fails_leaves_everything_to_the_parallel_start_that_succeeded(startrepo, monkeypatch, released, step, reason):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    second = _during(monkeypatch, step, lambda: h.start_task("a1.md", "S1"))
    first = h.start_task("a1.md", "S1")
    assert not first["ok"] and reason in first["reason"]
    assert second[0]["ok"] and second[0]["worktree_reused"] is (step == "_move_task_file")
    assert pathlib.Path(second[0]["worktree"]).is_dir()
    assert _locked_tasks(ctx) == {"S1": ["a1.md"]} and released == []
    other = h.start_task("a1.md", "S2")
    assert not other["ok"] and "Live lock" in other["reason"]


@pytest.mark.parametrize("added_meanwhile", [False, True])
def test_a_start_that_fails_leaves_its_worktree_to_another_task_of_the_batch(startrepo, monkeypatch, released, added_meanwhile):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "a2.md")
    if added_meanwhile:
        h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")

    def other():
        h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md", "a2.md")), encoding="utf-8")
        r = h.start_task("a2.md", "S1")
        (dirs["TODO"] / "a1.md").unlink()  # makes the move of the first start fail
        return r
    second = _during(monkeypatch, "_move_task_file", other)
    first = h.start_task("a1.md", "S1")
    assert not first["ok"] and second[0]["ok"] and pathlib.Path(second[0]["worktree"]).is_dir()
    assert _locked_tasks(ctx) == {"S1": ["a2.md"]} and released == ["a1.md"]


@pytest.mark.parametrize("second_succeeds", [True, False])
def test_a_start_that_fails_while_another_one_runs_leaves_it_the_lock(startrepo, monkeypatch, released, second_succeeds):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    real, second, both_locked, first_ended = h._ensure_worktree, [], threading.Event(), threading.Event()
    parallel = threading.Thread(target=lambda: second.append(h.start_task("a1.md", "S1")))

    def ensure(*args):
        if threading.current_thread() is parallel:
            both_locked.set()
            first_ended.wait(30)
            return real(*args) if second_succeeds else (None, False, False, "no wt")
        parallel.start()
        both_locked.wait(30)
        return None, False, False, "no wt"
    monkeypatch.setattr(h, "_ensure_worktree", ensure)
    try:
        assert not h.start_task("a1.md", "S1")["ok"]
        assert _locked_tasks(ctx) == {"S1": ["a1.md"]} and released == []
    finally:  # never let the thread outlive the test: it would then work on the real repository
        first_ended.set()
        parallel.join()
    assert second[0]["ok"] is second_succeeds
    assert _locked_tasks(ctx) == ({"S1": ["a1.md"]} if second_succeeds else {})
    assert released == ([] if second_succeeds else ["a1.md"])


def test_nobody_starts_a_task_of_the_batch_while_a_failed_start_is_undone(startrepo, monkeypatch, released):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "a2.md")
    with monkeypatch.context() as m:
        m.setattr(h, "_move_task_file", lambda s, w: "boom")
        during = [_during(m, step, lambda: [h.start_task(t, s)["reason"] for t, s in (
            ("a1.md", "S2"), ("a1.md", "S1"), ("a2.md", "S1"))]) for step in ("_remove_worktree", "claims_release")]
        assert h.start_task("a1.md", "S1")["reason"] == "boom"
    for (reasons,) in during:
        assert [r.split(" — ")[0] for r in reasons] == ["Live lock", "Live lock", "Live batch lock"]
        assert all("being undone" in r and "another session" not in r for r in reasons)
    assert _locked_tasks(ctx) == {} and released == ["a1.md"]
    assert _git(root, "worktree", "list").stdout.count("\n") == 1
    assert h.start_task("a1.md", "S2")["ok"]


def test_an_undo_does_not_block_the_edits_of_its_own_session(startrepo, monkeypatch, released):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _lock(ctx, "S1", ["a2.md"])
    monkeypatch.setattr(h, "_ensure_worktree", lambda *a: (None, False, False, "no wt"))
    edit = {"file_path": str(root / "src" / "a" / "x.py")}
    during = _during(monkeypatch, "claims_release", lambda: [_gate_blocks("Edit", edit, s) for s in ("S1", "S2")])
    assert not h.start_task("a1.md", "S1")["ok"] and during == [[False, True]]


@pytest.mark.parametrize("cause", ["locks not readable", "batch gone"])
def test_an_undo_that_cannot_tell_who_uses_the_worktree_keeps_it(startrepo, monkeypatch, released, cause):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    monkeypatch.setattr(h, "_move_task_file", lambda s, w: "boom")
    load, unreadable = h.load_locks, [{"sessions": {}, "unreadable": True}]

    def other():
        if cause == "batch gone":
            h.BATCH_FILE.write_text("# Batching\n", encoding="utf-8")
        else:  # Windows, while another process replaces the file
            monkeypatch.setattr(h, "load_locks", lambda: unreadable.pop() if unreadable else load())
    _during(monkeypatch, "_remove_worktree", other)
    assert h.start_task("a1.md", "S1")["reason"] == "boom"
    assert (root.parent / f"{root.name}-batch-a").is_dir() and _locked_tasks(ctx) == {}


def test_a_start_that_fails_undoes_nothing_once_another_session_took_the_task(startrepo, monkeypatch, released):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    monkeypatch.setattr(h, "_move_task_file", lambda s, w: _lock(ctx, "S2", ["a1.md"]) or "boom")  # after a purge
    assert h.start_task("a1.md", "S1")["reason"] == "boom"
    assert _locked_tasks(ctx) == {"S2": ["a1.md"]} and released == []
    assert (root.parent / f"{root.name}-batch-a").is_dir()


def test_an_undo_that_breaks_still_frees_the_lock(startrepo, monkeypatch, released):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    monkeypatch.setattr(h, "_ensure_worktree", lambda *a: (None, False, False, "no wt"))
    monkeypatch.setattr(h, "claims_release", lambda s: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        h.start_task("a1.md", "S1")
    assert _locked_tasks(ctx) == {}


def test_the_lock_of_an_undo_that_is_killed_expires_within_minutes(startrepo, monkeypatch, released):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    monkeypatch.setattr(h, "_ensure_worktree", lambda *a: (None, False, False, "no wt"))
    during = _during(monkeypatch, "claims_release", h.load_locks)
    h.start_task("a1.md", "S1")
    now = datetime.datetime.now()
    assert h.purge_stale_locks(during[0], now) == []
    assert len(h.purge_stale_locks(during[0], now + datetime.timedelta(minutes=11))) == 1


@pytest.mark.parametrize("locked_by_another", [True, False])
def test_a_refused_start_removes_the_task_it_fetched_unless_another_session_took_it(startrepo, monkeypatch, released, locked_by_another):
    root, dirs, ctx = startrepo
    monkeypatch.setattr(h, "claims_materialize", lambda s: _put(dirs, "TODO", s) or {"ok": True})
    _during(monkeypatch, "_try_claim_lock", lambda: _lock(ctx, "S2", ["a1.md" if locked_by_another else "a2.md"]))
    assert not h.start_task("a1.md", "S1")["ok"]
    assert (dirs["TODO"] / "a1.md").is_file() is locked_by_another


@pytest.mark.parametrize("times", [1, ALWAYS])
@pytest.mark.parametrize("what", ["read", "replace"])
@pytest.mark.parametrize("when", ["undo begins", "undo ends"])
def test_an_undo_that_cannot_reach_the_locks_erases_none(startrepo, monkeypatch, released, refused, when, what, times):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "CURRENT_TASKS", "b1.md")
    _lock(ctx, "S2", ["b1.md"])
    monkeypatch.setattr(h, "_ensure_worktree", lambda *a: (None, False, False, "no wt"))
    _during(monkeypatch, "_undo_start" if when == "undo begins" else "claims_release", lambda: refused.update({what: times}))
    reason = h.start_task("a1.md", "S1")["reason"]
    refused.update({what: 0})
    assert reason.startswith("no wt") and ("not fully undone" in reason) is (times == ALWAYS)
    left = {"undo begins": {"S1": ["a1.md"]}, "undo ends": {"S1:undo": ["a1.md"]}}[when]  # until it expires
    assert _locked_tasks(ctx) == {"S2": ["b1.md"], **(left if times == ALWAYS else {})}
    assert released == ([] if when == "undo begins" and times == ALWAYS else ["a1.md"])


@pytest.mark.parametrize("times", [1, ALWAYS])
def test_an_undo_that_cannot_read_the_locks_keeps_the_worktree_of_another_task(startrepo, monkeypatch, released, refused, times):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _put(dirs, "TODO", "a2.md")

    def other():
        (dirs["TODO"] / "a1.md").unlink()  # makes the move of the first start fail
        return h.start_task("a2.md", "S1")
    second = _during(monkeypatch, "_move_task_file", other)
    _during(monkeypatch, "_undo_start", lambda: refused.update(read=times))
    first = h.start_task("a1.md", "S1")
    refused.update(read=0)
    assert not first["ok"] and second[0]["ok"] and pathlib.Path(second[0]["worktree"]).is_dir()
    assert _locked_tasks(ctx) == {"S1": ["a1.md", "a2.md"] if times == ALWAYS else ["a2.md"]}


@pytest.mark.parametrize("what", ["read", "write", "replace"])
def test_a_start_gets_over_a_refused_access_to_the_locks(startrepo, refused, what):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _lock(ctx, "S2", ["b1.md"])
    refused[what] = 1
    assert h.start_task("a1.md", "S1")["ok"] and refused[what] == 0
    assert _locked_tasks(ctx) == {"S2": ["b1.md"], "S1": ["a1.md"]}


@pytest.mark.parametrize("what", ["read", "write", "replace"])
def test_a_start_is_refused_when_the_locks_cannot_be_reached(startrepo, monkeypatch, released, refused, what):
    root, dirs, ctx = startrepo
    monkeypatch.setattr(h, "claims_materialize", lambda s: _put(dirs, "TODO", s) or {"ok": True})
    holds = "a1.md" if what == "read" else "b1.md"
    _lock(ctx, "S2", [holds])
    refused[what] = ALWAYS
    r = h.start_task("a1.md", "S1")
    refused[what] = 0
    assert not r["ok"] and "crew_lock.json cannot be read or written" in r["reason"]
    assert _locked_tasks(ctx) == {"S2": [holds]}
    assert (dirs["TODO"] / "a1.md").is_file() is (what == "read")  # S2 may be using the file that was fetched


def test_a_worktree_is_not_an_orphan_when_the_locks_cannot_be_read(startrepo, refused):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    assert h.start_task("a1.md", "S1")["ok"]
    refused["read"] = ALWAYS
    assert h.crew_status()["orphan_worktrees"] == []


def test_the_mutex_waits_when_windows_refuses_its_file(repo, monkeypatch):
    opened, refusals = os.open, [PermissionError(13, "being deleted")]

    def refuse_once(path, *a, **k):
        if str(path) == str(h.LOCKS_MUTEX) and refusals:
            raise refusals.pop()
        return opened(path, *a, **k)
    monkeypatch.setattr(os, "open", refuse_once)
    with h.LocksMutex():
        assert h.LOCKS_MUTEX.exists()


@pytest.mark.parametrize("event, what, times", [
    ("Stop", "read", 1), *((e, w, ALWAYS) for e in ("Stop", "SessionEnd") for w in ("read", "write", "replace"))])
def test_the_end_of_a_turn_that_cannot_reach_the_locks_leaves_all_to_the_next_one(startrepo, monkeypatch, capsys, refused, event, what, times):
    root, dirs, ctx = startrepo
    _put(dirs, "CURRENT_TASKS", "b1.md")
    _run_stop(monkeypatch, capsys, "S2")
    _put(dirs, "CURRENT_TASKS", "a1.md")  # moved by hand: only the end of a turn takes its lock
    _lock(ctx, "S2", ["b1.md"])
    (ctx / "BATCH_LOCKS.md").write_text("as before", encoding="utf-8")
    refused[what] = times
    _run_stop(monkeypatch, capsys, "S1", event)
    refused[what] = 0
    if times == ALWAYS:
        assert _locked_tasks(ctx) == {"S2": ["b1.md"]}
        assert (ctx / "BATCH_LOCKS.md").read_text(encoding="utf-8") == "as before"
    _run_stop(monkeypatch, capsys, "S1")
    assert _locked_tasks(ctx) == {"S2": ["b1.md"], "S1": ["a1.md"]}


def test_a_start_that_fails_keeps_a_lock_taken_without_start(startrepo, monkeypatch, released):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _lock(ctx, "S1", ["a1.md"])  # by the hook at the end of a turn, or by an older engine
    monkeypatch.setattr(h, "_ensure_worktree", lambda *a: (None, False, False, "no wt"))
    assert not h.start_task("a1.md", "S1")["ok"]
    assert _locked_tasks(ctx) == {"S1": ["a1.md"]} and released == []


def test_start_refuses_a_worktree_that_git_did_not_finish(startrepo):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    folder = root.parent / f"{root.name}-batch-a"
    _git(root, "worktree", "add", "-q", "--no-checkout", "-b", "crew/batch-a", str(folder))  # no index: stopped halfway
    r = h.start_task("a1.md", "S1")
    assert not r["ok"] and f'git worktree remove -f -f "{folder.as_posix()}"' in r["reason"]
    assert _locked_tasks(ctx) == {} and (dirs["TODO"] / "a1.md").is_file() and folder.is_dir()
    _git(root, "worktree", "remove", "-f", "-f", str(folder))
    assert h.start_task("a1.md", "S1")["ok"] and (folder / "crew" / "CURRENT_TASKS" / "a1.md").is_file()


def test_start_rollback_keeps_a_branch_that_predates_the_call(startrepo, monkeypatch):
    root, dirs, ctx = startrepo
    _git(root, "branch", "crew/batch-a")  # unmerged batch work living on a branch with no worktree
    _put(dirs, "TODO", "a1.md")
    monkeypatch.setattr(h, "_move_task_file", lambda s, w: "boom")
    assert not h.start_task("a1.md", "S1")["ok"]
    assert "crew/batch-a" in _git(root, "branch", "--list", "crew/batch-a").stdout
    assert _git(root, "worktree", "list").stdout.count("\n") == 1


def test_start_readds_a_worktree_whose_directory_was_deleted(startrepo):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    first = h.start_task("a1.md", "S1")
    assert first["ok"]
    shutil.rmtree(first["worktree"], ignore_errors=True)  # leaves a `prunable` entry behind
    r = h.start_task("a1.md", "S1")
    assert r["ok"] and pathlib.Path(r["worktree"]).is_dir() and r["worktree_reused"] is False


def test_start_rollback_regenerates_batch_locks_md(startrepo, monkeypatch):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    monkeypatch.setattr(h, "_move_task_file", lambda s, w: "boom")
    assert not h.start_task("a1.md", "S1")["ok"]
    md = ctx / "BATCH_LOCKS.md"
    assert not md.exists() or "S1" not in md.read_text(encoding="utf-8")


def test_failed_resume_keeps_the_lock_it_already_held(startrepo, monkeypatch):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    assert h.start_task("a1.md", "S1")["ok"]
    monkeypatch.setattr(h, "_ensure_worktree", lambda *a: (None, False, False, "no wt"))
    assert not h.start_task("a1.md", "S1")["ok"]
    assert _locked_tasks(ctx) == {"S1": ["a1.md"]}


def test_restart_after_worktree_only_move_is_a_noop_move(startrepo):
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    first = h.start_task("a1.md", "S1")
    assert first["ok"]
    # ROOT still has TODO/a1.md (the move happened in the worktree only); a restarted session starts again
    assert (dirs["TODO"] / "a1.md").exists()
    r = h.start_task("a1.md", "S1")
    assert r["ok"] and _locked_tasks(ctx) == {"S1": ["a1.md"]}
    assert (pathlib.Path(r["worktree"]) / "crew" / "CURRENT_TASKS" / "a1.md").is_file()


def test_start_tracked_in_root_but_absent_from_branch_falls_back_to_plain_move(startrepo):
    root, dirs, ctx = startrepo
    _git(root, "branch", "crew/batch-a")  # branch predates the task
    _put(dirs, "TODO", "a1.md")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    r = h.start_task("a1.md", "S1")
    assert r["ok"] and (dirs["CURRENT_TASKS"] / "a1.md").exists()


def test_start_invalid_slug_and_missing_session(startrepo, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    assert "invalid" in h.start_task("../x.md", "S1")["reason"]
    assert "session" in h.start_task("a1.md")["reason"]


# --- close <slug> --phase post: batch worktree integration ----------

@pytest.fixture
def integrepo(startrepo):
    """Batch A started (a1 in CURRENT_TASKS, worktree + branch crew/batch-a), a1's work committed on the branch."""
    root, dirs, ctx = startrepo
    _put(dirs, "TODO", "a1.md")
    r = h.start_task("a1.md", "S1")
    assert r["ok"]
    wt = pathlib.Path(r["worktree"])
    _git(wt, "config", "user.email", "t@t.local")
    _git(wt, "config", "user.name", "t")
    (wt / "feature.txt").write_text("work\n", encoding="utf-8")
    _git(wt, "add", "feature.txt")
    _git(wt, "commit", "-qm", "feat: a1")
    (dirs["CURRENT_TASKS"] / "a1.md").unlink()  # closed: the Stop hook already removed the task file
    return root, dirs, wt


def test_integrate_clean_fast_forwards_main_and_removes_worktree_and_branch(integrepo):
    root, dirs, wt = integrepo
    _git(root, "commit", "--allow-empty", "-qm", "main moved on")  # forces a real rebase
    r = h.close_post("a1.md")
    assert r["ok"] and r["integrated"] is True and r["branch"] == "crew/batch-a"
    assert (root / "feature.txt").is_file()
    assert not wt.exists() and _git(root, "branch", "--list", "crew/batch-a").stdout.strip() == ""
    assert _git(root, "log", "--format=%s", "-3").stdout.split("\n")[:2] == ["feat: a1", "main moved on"]  # linear


def test_integrate_does_nothing_while_other_tasks_of_the_batch_remain(integrepo):
    root, dirs, wt = integrepo
    _put(dirs, "CURRENT_TASKS", "a2.md")
    r = h.close_post("a1.md")
    assert r["ok"] and r["integrated"] is False and r["remaining"] == ["a2.md"]
    assert wt.is_dir() and not (root / "feature.txt").exists()
    (dirs["CURRENT_TASKS"] / "a2.md").rename(dirs["PAUSED"] / "a2.md")  # paused counts as remaining too
    assert h.close_post("a1.md")["remaining"] == ["a2.md"]


def test_integrate_conflict_aborts_rebase_and_lists_files(integrepo):
    root, dirs, wt = integrepo
    (root / "feature.txt").write_text("other\n", encoding="utf-8")
    _git(root, "add", "feature.txt")
    _git(root, "commit", "-qm", "main: same file")
    r = h.close_post("a1.md")
    assert not r["ok"] and r["integrated"] is False and r["conflicts"] == ["feature.txt"]
    assert wt.is_dir() and _git(root, "branch", "--list", "crew/batch-a").stdout.strip()
    assert not (pathlib.Path(_git(wt, "rev-parse", "--git-dir").stdout.strip()) / "rebase-merge").exists()
    assert _git(wt, "status", "--porcelain").stdout.strip() == ""


def test_integrate_refuses_a_dirty_worktree_without_touching_anything(integrepo):
    root, dirs, wt = integrepo
    (wt / "feature.txt").write_text("uncommitted\n", encoding="utf-8")
    r = h.close_post("a1.md")
    assert not r["ok"] and "uncommitted" in r["reason"] and wt.is_dir()
    assert not (root / "feature.txt").exists()


def test_integrate_without_a_worktree_is_a_noop(startrepo):
    root, dirs, ctx = startrepo
    r = h.close_post("a1.md")
    assert r["ok"] and r["integrated"] is False and "no worktree" in r["reason"]


def test_integrate_unknown_batch_and_cli_usage(startrepo, capsys):
    assert not h.close_post("nope.md")["ok"]
    assert not h.close_cli(["a1.md", "--phase", "bogus"])["ok"]


def test_integrate_refuses_untracked_files_and_a_shell_inside_the_worktree(integrepo, monkeypatch):
    root, dirs, wt = integrepo
    (wt / "scratch.txt").write_text("x\n", encoding="utf-8")
    r = h.close_post("a1.md")
    assert not r["ok"] and "untracked" in r["reason"] and wt.is_dir()
    (wt / "scratch.txt").unlink()
    monkeypatch.chdir(wt)
    r = h.close_post("a1.md")
    assert not r["ok"] and "inside the worktree" in r["reason"] and wt.is_dir()


def test_integrate_sees_a_sibling_task_that_only_exists_in_the_other_checkout(integrepo, monkeypatch):
    root, dirs, wt = integrepo
    (wt / "crew" / "PAUSED").mkdir(parents=True, exist_ok=True)
    (wt / "crew" / "PAUSED" / "a2.md").write_text("# T\n", encoding="utf-8")  # only in the worktree
    r = h.close_post("a1.md")
    assert r["ok"] and r["integrated"] is False and r["remaining"] == ["a2.md"] and wt.is_dir()


# --- checkpoints: PreCompact, 150k warning, digest, next-task (docs/v2, V2-17) ---

CHECKPOINT_TASK = "# Parser\n\n- [x] Read the format.\n- [ ] Write the parser.\n- [ ] Document it.\n"


def _checkpoint_path(root, slug="a1"):
    return root / "crew" / ".local" / "checkpoints" / f"{slug}.json"


def _save_checkpoint(root, slug="a1", age_sec=0, **notes):
    """A checkpoint written by the real module, then aged and given its notes."""
    from crewlib import checkpoint
    assert checkpoint.save(slug)["saved"]
    path = _checkpoint_path(root, slug)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["checkpoints"][0]["at"] -= age_sec
    data["checkpoints"][0]["notes"] = notes
    path.write_text(json.dumps(data), encoding="utf-8")


def _checkpoint_lines(digest):
    return [line for line in digest.splitlines() if line.startswith("[checkpoint]")]


def _run_precompact(monkeypatch, capsys, session_id="S1", **extra):
    payload = {"hook_event_name": "PreCompact", "session_id": session_id, "trigger": "manual",
               "custom_instructions": None, **extra}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    h.main()
    return capsys.readouterr().out


@pytest.mark.parametrize("trigger", ["manual", "auto"])
def test_precompact_saves_a_checkpoint_and_asks_the_summary_to_keep_the_essentials(repo, monkeypatch, capsys, trigger):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _lock(ctx, "S1", ["a1.md"])
    out = _run_precompact(monkeypatch, capsys, trigger=trigger)
    saved = json.loads(_checkpoint_path(root).read_text(encoding="utf-8"))["checkpoints"][0]
    assert saved["remaining"] == ["Write the parser.", "Document it."]
    assert len(out.strip().splitlines()) == 1 and not out.startswith("{")  # plain text: added to the instructions
    for word in ("a1", "decisions", "failed", "next step"):
        assert word in out


def test_precompact_without_a_task_creates_nothing(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    before = sorted(root.rglob("*"))
    assert _run_precompact(monkeypatch, capsys) == ""
    assert sorted(root.rglob("*")) == before


def test_precompact_ignores_the_task_of_another_session(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _lock(ctx, "S2", ["a1.md"])
    assert _run_precompact(monkeypatch, capsys) == ""
    assert not (root / "crew" / ".local").exists()


def test_precompact_saves_every_task_the_session_holds(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    for slug in ("a1.md", "a2.md"):
        _put(dirs, "CURRENT_TASKS", slug, CHECKPOINT_TASK)
    _lock(ctx, "S1", ["a1.md", "a2.md"])
    out = _run_precompact(monkeypatch, capsys)
    assert _checkpoint_path(root, "a1").is_file() and _checkpoint_path(root, "a2").is_file()
    assert "a1" in out and "a2" in out


def test_precompact_without_a_lock_does_not_guess_between_two_tasks(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    for slug in ("a1.md", "a2.md"):
        _put(dirs, "CURRENT_TASKS", slug, CHECKPOINT_TASK)
    assert _run_precompact(monkeypatch, capsys) == ""
    assert not (root / "crew" / ".local").exists()


def test_precompact_survives_a_worktree_removed_since(repo, monkeypatch, capsys):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _lock(ctx, "S1", ["a1.md"], worktree="../gone")
    assert "a1" in _run_precompact(monkeypatch, capsys)
    assert _checkpoint_path(root).is_file()


def test_precompact_leaves_a_paused_task_alone(repo, monkeypatch, capsys):
    """Its lock survives the pause, but the code no longer is what its checkpoint describes."""
    root, dirs, ctx = repo
    _put(dirs, "PAUSED", "a1.md", CHECKPOINT_TASK)
    _put(dirs, "CURRENT_TASKS", "a2.md", CHECKPOINT_TASK)
    _lock(ctx, "S1", ["a1.md", "a2.md"])
    out = _run_precompact(monkeypatch, capsys)
    assert "a2" in out and "a1" not in out
    assert _checkpoint_path(root, "a2").is_file() and not _checkpoint_path(root, "a1").exists()


@pytest.mark.parametrize("here, there, saved", [
    ("TODO", "PAUSED", False), ("PAUSED", "CURRENT_TASKS", True), ("CURRENT_TASKS", "PAUSED", False)])
def test_precompact_trusts_the_worktree_about_a_pause(repo, monkeypatch, capsys, here, there, saved):
    root, dirs, ctx = repo
    _put(dirs, here, "a1.md", CHECKPOINT_TASK)
    (root / "wt" / "crew" / there).mkdir(parents=True)
    (root / "wt" / "crew" / there / "a1.md").write_text(CHECKPOINT_TASK, encoding="utf-8")
    _lock(ctx, "S1", ["a1.md"], worktree="wt")
    _run_precompact(monkeypatch, capsys)
    assert _checkpoint_path(root).exists() == saved


def test_precompact_does_nothing_in_a_project_without_crew(repo, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(h, "CREW", tmp_path / "absent")
    monkeypatch.setattr(h, "_session_tasks", lambda *a: pytest.fail("looked for a task"), raising=False)
    assert _run_precompact(monkeypatch, capsys) == ""


def _precompact_process(root, patch):
    """The hook as a real process, `patch` being run on the checkpoint module first: (result, seconds)."""
    code = ("import runpy, sys, time; sys.path.insert(0, sys.argv[1]); import crewlib.checkpoint as c\n"
            f"{patch}\nsys.argv = [sys.argv[1] + '/crew_hook.py']\nrunpy.run_path(sys.argv[0], run_name='__main__')")
    payload = {"hook_event_name": "PreCompact", "session_id": "S1", "trigger": "auto"}
    began = time.monotonic()
    r = subprocess.run([sys.executable, "-c", code, str(pathlib.Path(h.__file__).resolve().parent)],
                       input=json.dumps(payload), capture_output=True, text=True, timeout=60,
                       env={**os.environ, "CLAUDE_PROJECT_DIR": str(root)})
    return r, time.monotonic() - began


def test_precompact_does_not_wait_for_a_stuck_git(repo):
    """Threads of a pool are joined when Python exits: the hook must leave without them."""
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _lock(ctx, "S1", ["a1.md"])
    r, seconds = _precompact_process(
        root, "import concurrent.futures as f\n"
              "def stuck(*a):\n    with f.ThreadPoolExecutor(1) as pool: pool.submit(time.sleep, 30).result()\n"
              "c.save = stuck")
    assert r.returncode == 0 and "next step" in r.stdout
    assert seconds < 15  # 3 s of waiting, plus what a loaded machine adds; 30 s if it waited


def test_precompact_failure_still_exits_0(repo):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _lock(ctx, "S1", ["a1.md"])
    r, _ = _precompact_process(root, "def broken(*a): raise OSError('disk full')\nc.save = broken")
    assert (r.returncode, r.stderr) == (0, "")
    assert "next step" in r.stdout


def test_precompact_is_declared_in_the_plugin_hooks():
    path = pathlib.Path(h.__file__).resolve().parent.parent / "hooks" / "hooks.json"
    entry = json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreCompact"][0]
    assert "matcher" not in entry  # manual and automatic
    assert "scripts/crew_hook.py" in entry["hooks"][0]["command"] and entry["hooks"][0]["timeout"] <= 5


def test_digest_checkpoint_line_gives_age_state_and_next_action(repo):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _lock(ctx, "S1", ["a1.md"])
    _save_checkpoint(root, age_sec=3 * 3600, next_action=["Write\nparse()"])
    lines = h.session_digest("S1").splitlines()
    assert lines[2].startswith("[in progress] a1.md")
    assert lines[1] == "[checkpoint] a1 — 3 h old, fresh — next: Write parse()"


def test_digest_checkpoint_line_falls_back_to_the_first_remaining_action(repo):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _save_checkpoint(root)
    assert _checkpoint_lines(h.session_digest("S1")) == ["[checkpoint] a1 — 0 min old, fresh — next: Write the parser."]


def test_digest_does_not_show_a_next_action_older_than_the_checkpoint(repo, monkeypatch, capsys):
    """An automatic save repeats the notes of the previous one: they say nothing about the work done since."""
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _lock(ctx, "S1", ["a1.md"])
    _save_checkpoint(root, next_action=["Write the parser, regex first"])
    assert _checkpoint_lines(h.session_digest("S1"))[0].endswith("next: Write the parser, regex first")
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK.replace("- [ ] Write", "- [x] Write"))
    _run_precompact(monkeypatch, capsys)
    assert _checkpoint_lines(h.session_digest("S1")) == ["[checkpoint] a1 — 0 min old, fresh — next: Document it."]


def test_digest_checkpoint_line_says_why_it_is_stale(repo):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _save_checkpoint(root)
    (root / "code.py").write_text("x = 1\n", encoding="utf-8")
    assert "stale (files changed since)" in _checkpoint_lines(h.session_digest("S1"))[0]
    (root / "code.py").unlink()
    _git(root, "checkout", "-qb", "other")
    assert "stale (branch mismatch: saved on " in _checkpoint_lines(h.session_digest("S1"))[0]


def test_digest_has_no_checkpoint_line_without_one_or_when_damaged(repo):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    assert _checkpoint_lines(h.session_digest("S1")) == []
    assert not (root / "crew" / ".local").exists()
    _save_checkpoint(root)
    _checkpoint_path(root).write_text("{", encoding="utf-8")
    assert _checkpoint_lines(h.session_digest("S1")) == []


def test_digest_shows_only_the_newest_checkpoint_of_several_tasks(repo):
    root, dirs, ctx = repo
    for slug in ("a1.md", "a2.md"):
        _put(dirs, "CURRENT_TASKS", slug, CHECKPOINT_TASK)
        _save_checkpoint(root, slug[:-3])
    old = time.time() - 9999
    os.utime(_checkpoint_path(root, "a2"), (old, old))
    lines = _checkpoint_lines(h.session_digest("S1"))
    assert len(lines) == 1 and lines[0].startswith("[checkpoint] a1 ")


def test_digest_with_a_checkpoint_stays_under_the_cap(repo):
    root, dirs, ctx = repo
    for i in range(20):  # as in test_digest_cap_truncates_and_keeps_head_sections
        _put(dirs, "CURRENT_TASKS", f"t{i}.md", f"# {'T' * 120}\n- [ ] x\n")
    _lock(ctx, "S1", ["t0.md"])
    _save_checkpoint(root, "t0", next_action=["N" * 300])
    digest = h.session_digest("S1")
    assert len(digest) <= h.DIGEST_CAP
    assert "[checkpoint] t0 " in digest  # shown first, so never cut


def test_digest_does_not_wait_for_a_stuck_checkpoint(repo, monkeypatch):
    from crewlib import checkpoint
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _save_checkpoint(root)
    monkeypatch.setattr(checkpoint, "show", lambda slug: time.sleep(20))
    monkeypatch.setattr(h, "CHECKPOINT_WAIT_SEC", 0.1)
    digest = h.session_digest("S1")
    assert "[in progress] a1.md" in digest and _checkpoint_lines(digest) == []


def test_next_task_resume_returns_the_checkpoint(repo):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    assert "checkpoint" not in h.next_task("S1")
    _save_checkpoint(root)
    assert h.next_task("S1")["checkpoint"] == {"path": str(_checkpoint_path(root)), "freshness": "fresh"}
    (root / "code.py").write_text("x = 1\n", encoding="utf-8")
    assert h.next_task("S1")["checkpoint"] == {
        "path": str(_checkpoint_path(root)), "freshness": "stale", "reason": "files changed since"}


def test_next_task_start_returns_the_checkpoint_of_a_task_begun_in_a_worktree(repo):
    """Tracked tasks move in the worktree only: once /clear has released the lock, the task looks new here."""
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", CHECKPOINT_TASK)
    assert "checkpoint" not in h.next_task("S1")
    _save_checkpoint(root)
    r = h.next_task("S1")
    assert (r["action"], r["checkpoint"]["freshness"]) == ("start", "fresh")


def test_next_task_reports_a_checkpoint_it_cannot_read(repo):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _save_checkpoint(root)
    _checkpoint_path(root).write_text("{", encoding="utf-8")
    assert h.next_task("S1")["checkpoint"] == {
        "path": str(_checkpoint_path(root)), "freshness": "unknown", "reason": "checkpoint of a1 unreadable"}


def _budget_warning(tmp_path, session_id="S1", lines=None):
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join(map(json.dumps, lines or [_reply("10:00")])) + "\n", encoding="utf-8")
    return h.check_context_budget({"transcript_path": str(path), "session_id": session_id})[0]


def _at(clock):
    return f"2026-12-23T{clock}:00.000Z"


def _reply(clock, ttl="1h", **extra):
    usage = {"input_tokens": 160_000, "cache_creation": {f"ephemeral_{ttl}_input_tokens": 10}}
    return {"type": "assistant", "timestamp": _at(clock), "message": {"role": "assistant", "usage": usage}, **extra}


def _prompt(clock, **extra):
    return {"type": "user", "timestamp": _at(clock), "message": {"role": "user", "content": "go on"}, **extra}


def _result(clock):
    return {"type": "user", "timestamp": _at(clock),
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}}


def test_context_warning_names_the_command_then_clear_and_crew_start(repo, tmp_path):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    _lock(ctx, "S1", ["a1.md"])
    text = _budget_warning(tmp_path)
    command = f'CLAUDE_PROJECT_DIR="{root.as_posix()}" python "{pathlib.Path(h.__file__).resolve().with_name("crew_tools.py").as_posix()}" checkpoint save a1 --notes -'
    assert command in text
    assert text.index(command) < text.index("/clear") < text.index("/crew-start")
    assert "2 actions left" in text
    assert "JSON on stdin" in text and "failed_approaches" in text  # plain text would be refused


def test_context_warning_uses_the_projects_own_engine_by_its_short_path(repo, tmp_path, monkeypatch):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", CHECKPOINT_TASK)
    monkeypatch.setattr(h, "__file__", str(root / "crew" / "crew_hook.py"))
    assert "`python crew/crew_tools.py checkpoint save a1 --notes -`" in _budget_warning(tmp_path)


def test_context_warning_advises_to_go_on_when_one_action_is_left(repo, tmp_path):
    root, dirs, ctx = repo
    _put(dirs, "CURRENT_TASKS", "a1.md", "# T\n- [x] one\n- [ ] two\n")
    text = _budget_warning(tmp_path)
    assert "1 action left" in text and "finish" in text and "/crew-close-task" in text
    assert "/clear" not in text


def test_context_warning_reads_the_task_in_its_worktree(repo, tmp_path):
    root, dirs, ctx = repo
    _put(dirs, "TODO", "a1.md", CHECKPOINT_TASK)
    worktree = root / "wt"
    (worktree / "crew" / "CURRENT_TASKS").mkdir(parents=True)
    (worktree / "crew" / "CURRENT_TASKS" / "a1.md").write_text("# T\n- [x] one\n- [ ] two\n", encoding="utf-8")
    _lock(ctx, "S1", ["a1.md"], worktree="wt")
    assert "1 action left" in _budget_warning(tmp_path)


def test_context_warning_without_a_task_has_no_checkpoint_command(repo, tmp_path):
    text = _budget_warning(tmp_path)
    assert "/clear" in text and "checkpoint" not in text


@pytest.mark.parametrize("name", ["LIFECYCLE.md", "CYCLE_DE_VIE.md"])
def test_context_warning_names_the_lifecycle_doc_of_the_project(repo, tmp_path, name):
    root, dirs, ctx = repo
    (ctx / name).write_text("# Lifecycle\n", encoding="utf-8")
    text = _budget_warning(tmp_path)
    assert f"crew/CLAUDE_CONTEXT/{name}" in text
    assert ("CYCLE_DE_VIE" in text) == (name == "CYCLE_DE_VIE.md")


@pytest.mark.parametrize("lines, gap", [
    ([_reply("08:00"), _prompt("10:30"), _reply("10:31")], "2 h"),
    ([_reply("08:00"), _prompt("08:50"), _reply("08:51")], None),  # within the TTL
    ([_reply("08:00", "5m"), _prompt("08:20"), _reply("08:21", "5m")], "20 min"),
    ([_reply("08:00", "5m"), _prompt("08:20"), _reply("08:21")], None),  # small 5m blocks beside a 1h prefix
    ([_reply("08:00"), _prompt("08:01"), _reply("08:02"), _result("09:32"), _reply("09:33")], "90 min"),  # long command
    ([_reply("08:00", "5m"), _prompt("08:01"), _reply("08:19", "5m")], None),  # a long answer is not a pause
    ([_reply("05:00"), _prompt("08:00"), _reply("08:01"), _prompt("08:02"), _reply("08:03")], None),  # an earlier turn
    ([_reply("08:00"), _prompt("10:30"), _prompt("10:30", isMeta=True), _reply("10:31")], "2 h"),
    ([_reply("08:00"), _reply("10:29", isSidechain=True), _prompt("10:30"), _reply("10:31")], "2 h"),
])
def test_context_warning_says_when_the_cache_went_cold(repo, tmp_path, lines, gap):
    text = _budget_warning(tmp_path, lines=lines)
    assert ("cache" in text) == bool(gap)
    if gap:
        assert f"after a {gap} pause" in text


# --- repositories that are not crew projects ----------------------------------

_HOOK_EVENTS = ("SessionStart", "PreCompact", "PreToolUse", "Stop", "SessionEnd")
_WRITING_COMMANDS = [
    "crew_hook.py start a.md --session S1", "crew_hook.py ignore add a.md", "crew_hook.py ignore snapshot",
    "crew_hook.py collab on --name Bob", "crew_hook.py collab off", "crew_hook.py close a.md --phase post",
    "crew_tools.py index update", "crew_tools.py signals next --session S1", "crew_tools.py telemetry import",
    "crew_tools.py efficiency", "crew_tools.py checkpoint save a", "crew_tools.py knowledge add -"]
_FINDING = {"category": "failed-approach", "body": "Calling it twice fails.", "sources": [{"path": "a.py"}]}


def _run_engine(root, command, stdin=None, plugin=None):
    """`plugin`: folder of another engine, then started without CLAUDE_PROJECT_DIR."""
    script, *args = command.split()
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(root), "CLAUDE_CONFIG_DIR": str(root.parent / "claude")}
    if plugin:
        del env["CLAUDE_PROJECT_DIR"]
    engine = plugin or pathlib.Path(h.__file__).parent
    return subprocess.run([sys.executable, str(engine / script), *args], cwd=root, env=env,
                          input=json.dumps(stdin or {}), capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=60)


def _hook_payload(event):
    return {**_git_mv_payload("a.md"), "hook_event_name": event}


def _spec(root):
    path = root / "docs" / "superpowers" / "specs" / "2026-01-01-foo-design.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Foo\n", encoding="utf-8")
    return {"tool_name": "Write", "tool_input": {"file_path": str(path)}}


def _tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in root.rglob("*")
            if p.relative_to(root).parts[0] != ".git"}


@pytest.mark.parametrize("with_crew, with_variable", [(False, True), (True, True), (True, False)],
                         ids=["no crew folder", "a crew folder of its own", "without the variable"])
def test_nothing_is_written_in_a_repository_that_is_not_a_crew_project(tmp_path, with_crew, with_variable):
    from test_crewlib_doctor import _copy_engine
    plugin = None
    if not with_variable:  # never the engine of this repository: it would fall back to this project
        plugin = tmp_path / "plugin" / "scripts"
        plugin.mkdir(parents=True)
        _copy_engine(plugin)
        shutil.copy(pathlib.Path(h.__file__).with_name("spec_to_task_hook.py"), plugin)
    runs = [(f"crew_hook.py {event}", "crew_hook.py", _hook_payload(event)) for event in _HOOK_EVENTS]
    # crew_tools.py without the variable: see test_the_plugin_engine_refuses_a_folder_without_a_project
    runs += [(c, c, _FINDING) for c in _WRITING_COMMANDS if with_variable or c.startswith("crew_hook.py")] + [("spec hook", "spec_to_task_hook.py", None)]

    template = tmp_path / "template"
    template.mkdir()
    (template / "a.py").write_text("a = 1\n", encoding="utf-8")
    if with_crew:
        for folder in ("TODO", "CURRENT_TASKS"):
            (template / "crew" / folder).mkdir(parents=True)
        (template / "crew" / "TODO" / "a.md").write_text("# a\n", encoding="utf-8")
    _git(template, "init", "-q", "--template=")
    _git(template, "add", "-A")
    assert _git(template, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "c").returncode == 0

    def changed(numbered):
        number, (name, command, stdin) = numbered
        root = tmp_path / str(number) / "projet é"
        shutil.copytree(template, root)
        stdin = stdin or _spec(root)
        before = _tree(root)
        _run_engine(root, command, stdin, plugin)
        return name, sorted(set(_tree(root).items()) ^ set(before.items()))

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        assert {name: [path for path, _ in diff] for name, diff in pool.map(changed, enumerate(runs)) if diff} == {}
    assert not (tmp_path / "plugin" / "crew").exists()  # without the variable, the hook takes the plugin for the project


@pytest.mark.parametrize("command", ["start a.md --session S1", "ignore add a.md", "collab on --name Bob", "collab off"])
def test_a_refused_command_says_there_is_no_crew_project(tmp_path, command):
    r = _run_engine(tmp_path, f"crew_hook.py {command}")
    out = json.loads(r.stdout)
    assert out["ok"] is False and "no crew project" in out["reason"]


def test_hooks_still_write_in_a_worktree_whose_crew_folder_is_ignored_by_git(tmp_path):
    """Such a worktree has no crew/ at all: the main checkout tells that it is a crew project."""
    main = _fake_main(tmp_path)
    worktree = _fake_worktree(tmp_path, main)
    _run_engine(worktree, "spec_to_task_hook.py", _spec(worktree))
    assert (worktree / "crew" / "TODO" / "foo.md").is_file()
    _run_engine(worktree, "crew_hook.py", _hook_payload("Stop"))
    assert (main / "crew" / "CLAUDE_CONTEXT" / "crew_lock.json").is_file()
    assert (worktree / "crew" / "CLAUDE_CONTEXT" / ".task_state.json").is_file()
