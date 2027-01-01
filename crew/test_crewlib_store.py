# -*- coding: utf-8 -*-
"""Tests for crewlib/gitstate.py and crewlib/store.py: real Git repositories, real
databases and real processes, in paths with a space and an accent."""
import itertools
import json
import os
import pathlib
import sqlite3
import statistics
import subprocess
import sys
import threading
import time

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
from crewlib import gitstate, store  # noqa: E402

needs_symlink = pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs a privilege on Windows")


def _git(cwd, *args, **kw):
    r = subprocess.run(["git", *args], cwd=str(cwd), stdin=subprocess.DEVNULL, capture_output=True, timeout=60, **kw)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    return r.stdout.decode("utf-8").strip()


def _write(root, rel, data):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _record_runs(monkeypatch):
    """List filled with the command lines started from now on (they still run)."""
    calls = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(cmd) or real(cmd, **kw))
    return calls


@pytest.fixture
def repo(tmp_path):
    """<tmp>/dépôt é: a repository on `main` with no commit."""
    root = tmp_path / "dépôt é"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "user.email", "t@example.invalid")
    return root


def _commit(root):
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "c")


# --- speed: what the other tests compare the code with ------------------------

def _loop():
    counts = {}
    for i in range(1_000_000):
        counts[i % 1000] = counts.get(i % 1000, 0) + 1


def _read(files):
    for path in files:
        path.read_text(encoding="utf-8").split()


def _timed(step):
    start = time.process_time()
    return step(), time.process_time() - start


def _cost(work, reference):
    """What each call of `work` returns, and its CPU time as a multiple of the one of `reference` (median of 3).
    Seconds of CPU vary by more than two on the same code, with the machine and its load. `reference` must do the same
    kind of work (calculation, memory, files): no machine is slower for everything by the same factor."""
    results, costs, before = [], [], _timed(reference)[1]
    for _ in range(3):
        out, spent = _timed(work)
        after = _timed(reference)[1]
        results.append(out)
        costs.append(2 * spent / (before + after))
        before = after
    cost = statistics.median(costs)
    print(f"cost {cost:.2f} (rounds: {', '.join(f'{c:.2f}' for c in costs)}); last: {spent:.2f} s of CPU, reference {after:.2f} s")
    return results, cost


# --- gitstate ---------------------------------------------------------------

def test_blobs_of_a_clean_checkout_are_the_index_ids(repo):
    _write(repo, "a.py", b"a\n")
    _write(repo, "sous dossier/é.py", b"e\n")
    _commit(repo)
    assert gitstate.blobs(repo) == {"a.py": _git(repo, "rev-parse", "HEAD:a.py"),
                                    "sous dossier/é.py": _git(repo, "rev-parse", "HEAD:sous dossier/é.py")}


def test_blobs_follow_the_working_tree(repo):
    for name in ("same", "edited", "deleted", "staged"):
        _write(repo, name, b"old\n")
    _write(repo, ".gitignore", b"ignored\n")
    _commit(repo)
    before = gitstate.blobs(repo)
    _write(repo, "edited", b"new\n")
    _write(repo, "staged", b"new\n")
    _git(repo, "add", "staged")
    _write(repo, "dossier/untracked é", b"new\n")
    _write(repo, "ignored", b"new\n")
    (repo / "deleted").unlink()
    new = _git(repo, "hash-object", "edited")
    assert new != before["same"]
    assert gitstate.blobs(repo) == {".gitignore": before[".gitignore"], "same": before["same"], "edited": new,
                                    "staged": new, "dossier/untracked é": new}
    _write(repo, "edited", b"old\n")
    assert gitstate.blobs(repo)["edited"] == before["edited"]


def test_dirty_files_are_hashed_as_git_would_store_them(repo):
    """CRLF in the working tree, LF in the blob: same id before and after the commit."""
    _write(repo, ".gitattributes", b"*.txt text eol=crlf\n")
    _write(repo, "a.txt", b"one\r\ntwo\r\n")
    dirty = gitstate.blobs(repo)["a.txt"]
    _commit(repo)
    assert dirty == _git(repo, "rev-parse", "HEAD:a.txt")


def test_blobs_of_a_project_below_the_git_root(repo):
    """Monorepo: paths relative to the project, nothing from outside it."""
    _write(repo, "outside", b"o\n")
    _write(repo, "pkg é/tracked", b"t\n")
    _commit(repo)
    _write(repo, "pkg é/untracked", b"u\n")
    _write(repo, "pkg é/tracked", b"changed\n")
    project = repo / "pkg é"
    assert gitstate.blobs(project) == {"tracked": _git(project, "hash-object", "tracked"),
                                       "untracked": _git(project, "hash-object", "untracked")}
    assert gitstate.snapshot(project)["dirty"] == ["tracked", "untracked"]


def test_a_conflicted_file_is_hashed_from_the_working_tree(repo):
    _write(repo, "f", b"base\n")
    _commit(repo)
    _git(repo, "checkout", "-q", "-b", "other")
    _write(repo, "f", b"other\n")
    _commit(repo)
    _git(repo, "checkout", "-q", "main")
    _write(repo, "f", b"main\n")
    _commit(repo)
    subprocess.run(["git", "merge", "other"], cwd=str(repo), stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    assert b"<<<<<<<" in (repo / "f").read_bytes()
    assert gitstate.blobs(repo) == {"f": _git(repo, "hash-object", "f")}
    assert gitstate.snapshot(repo)["dirty"] == ["f"]


def test_a_submodule_is_not_a_blob(repo):
    _git(repo, "init", "-q", "lib")
    _write(repo, "lib/x", b"x\n")
    _git(repo / "lib", "add", "x")
    _git(repo / "lib", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "c")
    _write(repo, "a", b"a\n")
    _commit(repo)
    assert _git(repo, "ls-files", "-s", "lib").startswith("160000 ")
    _write(repo, "lib/x", b"dirty\n")
    assert set(gitstate.blobs(repo)) == {"a"}


def test_files_outside_a_sparse_checkout_are_left_out(repo):
    _write(repo, "in/f", b"i\n")
    _write(repo, "out/f", b"o\n")
    _commit(repo)
    _git(repo, "sparse-checkout", "set", "in")
    assert not (repo / "out").exists()
    assert set(gitstate.blobs(repo)) == {"in/f"}


def test_a_file_hidden_from_git_by_hand_is_seen_as_it_is_on_disk(repo):
    """`update-index --skip-worktree` keeps local edits out of Git, the file is still there."""
    _write(repo, "conf.py", b"old\n")
    _commit(repo)
    _git(repo, "update-index", "--skip-worktree", "conf.py")
    _write(repo, "conf.py", b"local\n")
    assert gitstate.blobs(repo) == {"conf.py": _git(repo, "hash-object", "conf.py")}


def test_files_git_cannot_hash_do_not_cost_one_command_each(repo, monkeypatch):
    """A broken filter (LFS not installed...) fails on every file it covers."""
    _write(repo, ".gitattributes", b"*.bin filter=broken\n")
    _git(repo, "config", "filter.broken.clean", "exit 1")
    _git(repo, "config", "filter.broken.required", "true")
    _write(repo, "a.py", b"a\n")
    for i in range(8):
        _write(repo, f"f{i}.bin", b"x\n")
    monkeypatch.setattr(gitstate, "HASH_ATTEMPTS", 3)
    calls = _record_runs(monkeypatch)
    assert set(gitstate.blobs(repo)) == {".gitattributes", "a.py"}
    assert len(calls) == 3 + 3  # location, index, changed files, then the attempts


def test_a_file_deleted_during_the_scan_is_left_out(repo, monkeypatch):
    for i in range(5):
        _write(repo, f"f{i}", b"%d\n" % i)
    real = subprocess.run

    def run(cmd, **kw):
        if "hash-object" in cmd:
            (repo / "f2").unlink(missing_ok=True)
        return real(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert set(gitstate.blobs(repo)) == {"f0", "f1", "f3", "f4"}


@needs_symlink
def test_symlinks_are_never_followed(repo, tmp_path):
    _write(tmp_path, "secret", b"outside\n")
    (repo / "link").symlink_to(tmp_path / "secret")
    _write(repo, "a", b"a\n")
    assert set(gitstate.blobs(repo)) == {"a"}


@pytest.mark.skipif(os.name == "nt", reason="names not allowed on Windows")
def test_odd_file_names(repo):
    names = {'"quoted"', "new\nline", "cr\r", "back\\slash", '"b\\n\n'}
    for name in names:
        _write(repo, name, b"x\n")
    assert set(gitstate.blobs(repo)) == names


def test_snapshot(repo):
    assert gitstate.snapshot(repo) == {"ok": True, "branch": "main", "head": None, "dirty": [],
                                       "worktree": str(repo.resolve())}
    _write(repo, "a", b"a\n")
    _write(repo, "b", b"b\n")
    _commit(repo)
    head = _git(repo, "rev-parse", "HEAD")
    _write(repo, "a", b"changed\n")
    _write(repo, "é/new file", b"n\n")
    _git(repo, "mv", "b", "c d")
    snap = gitstate.snapshot(repo)
    assert (snap["branch"], snap["head"]) == ("main", head)
    assert snap["dirty"] == ["a", "b", "c d", "é/new file"]
    _git(repo, "checkout", "-q", "--detach")
    assert (gitstate.snapshot(repo)["branch"], gitstate.snapshot(repo)["head"]) == (None, head)


def test_snapshot_of_a_worktree_describes_that_worktree_only(repo, tmp_path):
    _write(repo, "a", b"a\n")
    _commit(repo)
    wt = tmp_path / "wt é"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    _write(repo, "only-main", b"m\n")
    _write(wt, "only-wt", b"w\n")
    snap = gitstate.snapshot(wt)
    assert (snap["branch"], snap["dirty"], snap["worktree"]) == ("side", ["only-wt"], str(wt.resolve()))
    assert set(gitstate.blobs(wt)) == {"a", "only-wt"}


def test_outside_git_is_unavailable_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert gitstate.blobs(tmp_path) is None
    snap = gitstate.snapshot(tmp_path)
    assert snap["ok"] is False and snap["reason"]
    assert gitstate.blobs(tmp_path / "missing") is None
    monkeypatch.setenv("PATH", "")  # no git at all
    assert gitstate.blobs(tmp_path) is None and gitstate.snapshot(tmp_path)["ok"] is False


def test_blobs_cost_does_not_depend_on_the_number_of_worktrees(repo, monkeypatch):
    _write(repo, "a", b"a\n")
    _commit(repo)
    _write(repo, "a", b"dirty\n")
    head = _git(repo, "rev-parse", "HEAD")
    calls = _record_runs(monkeypatch)
    expected = gitstate.blobs(repo)
    alone = len(calls)
    for i in range(300):  # registered by hand: `git worktree add` 300 times takes minutes
        admin = repo / ".git" / "worktrees" / f"w{i}"
        _write(admin, "HEAD", head.encode() + b"\n")
        _write(admin, "commondir", b"../..\n")
        _write(admin, "gitdir", str(repo.parent / f"w{i}" / ".git").encode("utf-8") + b"\n")
    assert _git(repo, "worktree", "list").count("\n") == 300
    calls.clear()
    assert gitstate.blobs(repo) == expected
    assert 0 < len(calls) == alone <= 4


# --- store ------------------------------------------------------------------

DAY = 86400


def usage():
    return store.Tables("usage", [["CREATE TABLE usage(at REAL, who TEXT)"]], {"usage": "at"})


def usage_v2():
    return usage()._replace(migrations=[*usage().migrations, ["ALTER TABLE usage ADD COLUMN n INTEGER",
                                                              "CREATE INDEX usage_at ON usage(at)"]])


def notes():
    return store.Tables("notes", [["CREATE TABLE note(body TEXT)"]])


@pytest.fixture
def project(tmp_path, monkeypatch):
    """<tmp>/mon projét with a crew/ folder; returns its future crew/.local."""
    root = tmp_path / "mon projét"
    (root / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    monkeypatch.setattr(store.crewlib, "main_root", lambda: root)
    return root / "crew" / ".local"


def _add(st, *rows):
    return st.write(lambda db: db.executemany("INSERT INTO usage(at, who) VALUES (?, ?)", rows))


def _who(st):
    return [r[0] for r in st.read("SELECT who FROM usage ORDER BY at")]


def _seed(*rows):
    with store.open(usage) as st:
        assert _add(st, *(rows or [(1, "old")])), st.reason


def _aside(local):
    return sorted(p.name for p in local.glob("crew.db.bad-*") if not p.name.endswith(("-wal", "-shm")))


def _tree(folder):
    return {str(p.relative_to(folder)): (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.rglob("*") if p.is_file()}


def test_rows_survive_a_reopening(project):
    _seed((2, "b"), (1, "a"))
    with store.open(usage) as st:
        assert st.ok and st.reason is None and st.replaced is None
        assert _who(st) == ["a", "b"]
        assert st.read("PRAGMA journal_mode") == [("wal",)]
        assert st.read("PRAGMA synchronous") == [(1,)]  # NORMAL: no disk flush per commit, still safe in WAL


def test_store_is_invisible_to_git(repo, monkeypatch):
    (repo / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    monkeypatch.setattr(store.crewlib, "main_root", lambda: repo)
    with store.open(usage) as st:
        assert _add(st, (1, "a"))
        assert _git(repo, "status", "--short", "-uall") == ""
    assert (repo / "crew" / ".local" / "crew.db").is_file()


def test_modules_declare_and_upgrade_their_tables_independently(project):
    _seed()
    with store.open(notes) as st:
        assert st.write(lambda db: db.execute("INSERT INTO note VALUES ('n')"))
    with store.open(usage_v2, notes) as st:
        assert st.replaced is None
        assert st.read("SELECT who, n FROM usage") == [("old", None)]
        assert st.read("SELECT body FROM note") == [("n",)]


def test_a_failing_migration_leaves_the_schema_unchanged(project):
    _seed()
    broken = usage()._replace(migrations=[*usage().migrations, ["ALTER TABLE usage ADD COLUMN n INTEGER", "NOT SQL"]])
    with pytest.raises(sqlite3.OperationalError):  # a bug of the module, not of the machine
        store.open(lambda: broken)
    with store.open(usage_v2) as st:
        assert st.read("SELECT who, n FROM usage") == [("old", None)]


def test_a_failed_write_is_rolled_back_and_the_bug_is_raised(project):
    def two_steps(db):
        db.execute("INSERT INTO usage VALUES (1, 'half')")
        raise KeyError("bug")
    with store.open(usage) as st:
        with pytest.raises(KeyError):
            st.write(two_steps)
        assert _who(st) == [] and _add(st, (2, "next")) and _who(st) == ["next"]


@pytest.mark.parametrize("wal", ["refused", "error"])
def test_wal_refused_falls_back_to_the_default_journal(project, monkeypatch, wal):
    class NoWal(sqlite3.Connection):
        """A file system without shared memory: SQLite keeps the old mode or gives an error."""
        def execute(self, sql, *args):
            if sql.lower().replace(" ", "") == "pragmajournal_mode=wal":
                if wal == "error":
                    return super().execute("SELECT * FROM no_shared_memory")
                sql = "PRAGMA journal_mode"
            return super().execute(sql, *args)
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: real(*a, **{**kw, "factory": NoWal}))
    _seed()
    with store.open(usage) as st:
        assert st.read("PRAGMA journal_mode") == [("delete",)] and _who(st) == ["old"]
        assert st.read("PRAGMA synchronous") == [(2,)]  # FULL: NORMAL could corrupt this journal


def _truncate(path):
    os.truncate(path, path.stat().st_size // 2)


def _garbage(path):
    path.write_bytes(b"not a database, " * 500)


def _newer_store(path):
    """As a later engine could leave it: even the store's own table has another shape."""
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 999")
    db.execute("ALTER TABLE store_module RENAME COLUMN version TO v")
    db.close()


def _newer_module(path):
    store.open(usage_v2).close()


@pytest.mark.parametrize("damage", [_truncate, _garbage])
def test_a_corrupt_database_is_set_aside_and_replaced(project, damage):
    _seed()
    damage(project / "crew.db")
    damaged = (project / "crew.db").read_bytes()
    with store.open(usage) as st:
        assert st.ok and _who(st) == []
        assert [st.replaced] == _aside(project)
        assert _add(st, (1, "new"))
    assert (project / st.replaced).read_bytes() == damaged
    with store.open(usage) as st:
        assert st.replaced is None and _who(st) == ["new"]


def test_only_the_last_two_bad_databases_are_kept(project):
    seen = []
    for _ in range(4):
        _seed()
        _garbage(project / "crew.db")
        with store.open(usage) as st:
            seen.append(st.replaced)
    assert _aside(project) == sorted(seen)[-2:] == seen[-2:]


def _damage_late_pages(project):
    """Damage that opening does not see."""
    _seed(*((i, "x" * 200) for i in range(500)))
    path = project / "crew.db"
    data = bytearray(path.read_bytes())
    data[4096 * 5:] = b"\xff" * (len(data) - 4096 * 5)
    path.write_bytes(data)


def test_corruption_met_during_use_is_repaired(project):
    _damage_late_pages(project)
    with store.open(usage) as st:
        assert st.ok and st.replaced is None
        assert st.read("SELECT count(who) FROM usage WHERE who > ''") is None  # not "0 rows"
        assert [st.replaced] == _aside(project) and "replaced" in st.reason
        assert _add(st, (1, "new")) and _who(st) == ["new"]


def test_corruption_repaired_by_another_session_is_still_a_failure_with_a_reason(project, monkeypatch):
    _damage_late_pages(project)
    real = store._set_aside
    with store.open(usage) as st:
        def load(corrupt=None, first=[True], load=st._load):  # the other session wins the race
            if corrupt and first:
                first.pop()
                st.close()
                real(st.path)
            return load(corrupt)
        monkeypatch.setattr(st, "_load", load)
        assert st.read("SELECT count(who) FROM usage WHERE who > ''") is None
        assert st.replaced is None and "replaced" in st.reason
        assert _add(st, (1, "new")) and st.reason is None


def test_prune_reports_a_replaced_database(project):
    _damage_late_pages(project)
    out = store.cli(["prune"])
    assert out["ok"] is True and [out["replaced"]] == _aside(project) and out["rows"] == {}
    assert store.cli(["prune"])["replaced"] is None


@pytest.mark.parametrize("upgrade", [_newer_store, _newer_module])
def test_a_newer_database_is_left_untouched(project, upgrade):
    """Worktrees with different engines share the store: the older one must not discard the history."""
    _seed()
    upgrade(project / "crew.db")
    before = _tree(project)
    with store.open(usage) as st:
        assert not st.ok and "newer" in st.reason and st.replaced is None
        assert st.read("SELECT 1") is None and _add(st, (2, "no")) is False
    assert _tree(project) == before


def test_a_newer_module_does_not_block_the_others(project):
    store.open(usage_v2).close()
    with store.open(notes) as st:
        assert st.write(lambda db: db.execute("INSERT INTO note VALUES ('n')")), st.reason


posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows refuses to rename or delete an open file")


@posix_only
def test_a_live_session_follows_a_replaced_database(project):
    _seed()
    with store.open(usage) as live:
        assert _who(live) == ["old"]
        _garbage(project / "crew.db")
        with store.open(usage) as other:
            assert other.replaced and _add(other, (1, "other"))
            assert _add(live, (2, "live")) and _who(live) == ["other", "live"]
        assert _add(live, (3, "again"))
    with store.open(usage) as st:
        assert _who(st) == ["other", "live", "again"]


@posix_only
def test_a_database_set_aside_while_another_process_opens_it(project, monkeypatch):
    """SQLite creates the `-wal` with the mode of crew.db, which it looks up by name: an I/O error if the
    file was renamed since the connection."""
    _seed()
    real, met = store._versions, []

    def versions(db):
        if not _aside(project):
            store._set_aside(project / "crew.db")
        try:
            return real(db)
        except sqlite3.OperationalError as exc:
            met.append(exc.sqlite_errorname)
            raise
    monkeypatch.setattr(store, "_versions", versions)
    with store.open(usage) as st:
        assert met == ["SQLITE_IOERR_FSTAT"]  # the real error: without it, this test proves nothing
        assert st.ok, st.reason
        assert _add(st, (2, "new")) and _who(st) == ["new"]


@pytest.mark.parametrize("moment", ["open", "close corrupt", "close live"])
def test_a_database_is_not_replaced_while_another_session_opens_or_closes_it(project, monkeypatch, moment):
    """SQLite finds `-wal` and `-shm` by name, one after the other, and its last close deletes them by name: if
    the database is replaced in between, those of the new one are deleted, with the rows committed there."""
    _seed()
    replacer, seen, arrived = threading.Thread(target=lambda: store.open(usage).close()), [], threading.Event()

    def setup_lock(*args, real=store._setup_lock, **shared):
        if not shared and threading.current_thread() is replacer:
            arrived.set()
        return real(*args, **shared)

    def pause():
        """During the first call only, let another session try to replace the database."""
        if not replacer.ident:
            replacer.start()
            assert arrived.wait(20)  # it has seen the damage and asks for the lock; the rename takes milliseconds
            time.sleep(0.5)
            seen.append(_aside(project))

    def disconnect(self, real=store.Store._disconnect):
        if moment != "open" and self._db is not None:
            pause()
        real(self)

    def state(self, real=store.Store._schema_state):
        if moment == "open":
            pause()
        return real(self)
    monkeypatch.setattr(store, "IN_USE_WAIT_SEC", 10)  # Windows: the rename is retried until the pause is over
    monkeypatch.setattr(store, "_setup_lock", setup_lock)
    monkeypatch.setattr(store.Store, "_disconnect", disconnect)
    monkeypatch.setattr(store.Store, "_schema_state", state)
    if moment == "close live":
        live = store.open(usage)
        _garbage(project / "crew.db")
        live.close()
    else:
        _garbage(project / "crew.db")
        store.open(usage).close()
    replacer.join(20)
    assert seen == [[]] and len(_aside(project)) == 1
    with store.open(usage) as st:
        assert _add(st, (1, "new")) and _who(st) == ["new"]


def test_a_session_that_closes_does_not_block_the_replacement(project, monkeypatch):
    """Windows renames the database only once the last session has closed it."""
    _seed()
    live, renaming, results = store.open(usage), threading.Event(), []
    _garbage(project / "crew.db")

    def set_aside(path, real=store._set_aside):
        renaming.set()
        return real(path)

    def replace():
        with store.open(usage) as st:
            results.append((_add(st, (1, "new")), st.reason))
    monkeypatch.setattr(store, "IN_USE_WAIT_SEC", 5)  # a slow machine must not fail the test
    monkeypatch.setattr(store, "_set_aside", set_aside)
    replacer = threading.Thread(target=replace)
    replacer.start()
    assert renaming.wait(20)
    time.sleep(0.1)
    live.close()
    replacer.join(20)
    assert results == [(True, None)]


def test_closing_does_not_wait_for_a_long_setup(project):
    """Another session migrates, or waits to: its lock may last as long as its own timeout."""
    _seed()
    st = store.open(usage)
    with store._setup_lock(project, 10):
        start = time.monotonic()
        st.close()
        assert time.monotonic() - start < 5  # the default timeout is 10 s
    with store.open(usage) as st:
        assert _who(st) == ["old"]


@pytest.mark.parametrize("replaced", [False, True])
def test_an_io_error_that_lasts_is_reported_in_time(project, monkeypatch, replaced):
    _seed()
    calls = []

    def versions(db):
        calls.append(db)
        exc = sqlite3.OperationalError("disk I/O error")
        exc.sqlite_errorcode = sqlite3.SQLITE_IOERR_READ
        raise exc
    monkeypatch.setattr(store, "_versions", versions)
    if replaced:  # another file at each look
        monkeypatch.setattr(store, "_inode", lambda path, ids=itertools.count(1): next(ids))
    start = time.monotonic()
    with store.open(usage, timeout=0.3) as st:
        assert time.monotonic() - start < 2
        assert not st.ok and st.reason == "local store unavailable: disk I/O error"
    assert len(calls) > 1 if replaced else len(calls) == 1


@posix_only
def test_a_live_session_survives_the_loss_of_the_folder(project):
    with store.open(usage) as live:
        assert _add(live, (1, "a"))
        os.rename(project, project.with_name("moved"))
        project.write_bytes(b"")
        assert _add(live, (2, "b")) is False and live.reason
        assert live.read("SELECT 1") is None


@posix_only
def test_a_live_session_survives_a_purge(project):
    with store.open(usage) as live:
        assert _add(live, (1, "purged"))
        assert store.cli(["purge", "--yes"])["ok"] is True
        assert _add(live, (2, "after"))
    with store.open(usage) as st:
        assert _who(st) == ["after"]
    assert (project / ".gitignore").read_text() == "*\n"


def test_an_inconsistent_search_index_does_not_discard_the_store(project):
    """SQLite reports it with a "corrupt" code although the database file is healthy."""
    def search():
        return store.Tables("search", [["CREATE TABLE doc(id INTEGER PRIMARY KEY, body TEXT)",
                                        "CREATE VIRTUAL TABLE doc_fts USING fts5(body, content=doc, content_rowid=id)"]])
    try:
        sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(x)")
    except sqlite3.OperationalError:
        pytest.skip("SQLite without FTS5")
    _seed()
    with store.open(usage, search) as st:
        assert st.write(lambda db: db.execute("INSERT INTO doc_fts(rowid, body) VALUES (1, 'ghost')"))
        assert st.read("SELECT body FROM doc_fts WHERE doc_fts MATCH 'ghost'") is None
        assert st.reason and st.replaced is None and _who(st) == ["old"]
    assert _aside(project) == []


def test_an_empty_gitignore_is_repaired(project):
    """Left by a disk that filled up between its creation and its content."""
    _write(project, ".gitignore", b"")
    _seed()
    assert (project / ".gitignore").read_text() == "*\n"


def _local_is_a_file(project):
    project.write_bytes(b"")


def _no_crew_folder(project):
    os.rename(project.parent, project.parent.with_name("elsewhere"))


def _not_a_crew_project(project):
    (project.parent / "CLAUDE_CONTEXT").rename(project.parent / "other")


@pytest.mark.parametrize("breakage", [_local_is_a_file, _no_crew_folder, _not_a_crew_project])
def test_store_unavailable_never_raises(project, breakage):
    breakage(project)
    before = sorted(project.parent.parent.rglob("*"))
    with store.open(usage) as st:
        assert not st.ok and st.reason
        assert _add(st, (1, "a")) is False
        assert st.read("SELECT * FROM usage") is None
    assert sorted(project.parent.parent.rglob("*")) == before


def test_the_reason_says_that_there_is_no_crew_project(project):
    """A repository may have a `crew` folder of its own."""
    _not_a_crew_project(project)
    with store.open(usage) as st:
        assert "no crew project in" in st.reason and str(project.parent.parent) in st.reason


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", int)() == 0, reason="needs POSIX permissions")
def test_read_only_folder_is_unavailable(project):
    project.parent.chmod(0o500)
    try:
        with store.open(usage) as st:
            assert not st.ok and st.reason
    finally:
        project.parent.chmod(0o700)


def test_disk_full_is_reported_and_loses_nothing(project):
    with store.open(usage) as st:
        assert _add(st, (1, "a"))
        pages = st.read("PRAGMA page_count")[0][0]
        st.read(f"PRAGMA max_page_count = {pages + 1}")  # SQLite then answers "disk is full"
        assert _add(st, *((i, "x" * 500) for i in range(100))) is False
        assert "full" in st.reason
        assert _who(st) == ["a"]


def test_a_locked_database_gives_up_after_the_callers_timeout(project):
    _seed()
    with store.open(usage) as holder, store.open(usage, timeout=0.3) as st:
        def hold(db):
            start = time.monotonic()
            assert _add(st, (2, "b")) is False
            assert time.monotonic() - start < 2 and "locked" in st.reason
        assert holder.write(hold)
        assert _add(st, (2, "b")) and st.reason is None


WORKER = """
import sys
sys.path.insert(0, sys.argv[1])
from crewlib import store
def usage():
    return store.Tables("usage", [["CREATE TABLE usage(at REAL, who TEXT)"]], {"usage": "at"})
sys.stdin.readline()
with store.open(usage) as st:
    for i in range(200):
        if not st.write(lambda db: db.execute("INSERT INTO usage VALUES (?, ?)", (i, sys.argv[2]))):
            sys.exit(st.reason)
"""


def _garbage_with_wal(path):
    """As left by a killed session: a `-wal` that holds a committed row."""
    with store.open(usage) as st:
        assert _add(st, (2, "in the wal"))
        wal = store._wal_of(path).read_bytes()
    assert wal
    _garbage(path)
    store._wal_of(path).write_bytes(wal)


@pytest.mark.parametrize("damage", [None, _truncate, _garbage_with_wal])
def test_eight_processes_in_two_checkouts_lose_no_row(tmp_path, monkeypatch, damage):
    from test_crew_hook import _two_checkouts
    main, wt = _two_checkouts(tmp_path)
    monkeypatch.setattr(store.crewlib, "main_root", lambda: main)
    if damage:
        _seed()
        damage(main / "crew" / ".local" / "crew.db")
    procs = [subprocess.Popen([sys.executable, "-c", WORKER, str(CREW), f"p{i}"], stdin=subprocess.PIPE,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              env={**os.environ, "CLAUDE_PROJECT_DIR": str(wt if i % 2 else main)}) for i in range(8)]
    for p in procs:  # all are started before the first one opens the store
        p.stdin.write(b"go\n")
        p.stdin.flush()
    assert [(p.communicate(timeout=120)[1].decode("utf-8", "replace"), p.returncode) for p in procs] == [("", 0)] * 8
    assert not (wt / "crew" / ".local").exists()
    with store.open(usage) as st:
        assert st.read("SELECT who, count(*), count(DISTINCT at) FROM usage GROUP BY who") == \
            [(f"p{i}", 200, 200) for i in range(8)]
    assert len(_aside(main / "crew" / ".local")) == (1 if damage else 0)


# --- store command ----------------------------------------------------------

def test_info_describes_the_store_and_writes_nothing(project):
    assert store.cli(["info"])["state"] == "missing"
    assert not project.exists()
    _seed((1, "a"), (2, "b"))
    before = _tree(project)
    out = store.cli(["info"])
    assert _tree(project) == before
    assert (out["ok"], out["state"], out["tables"]["usage"]) == (True, "ok", 2)
    assert out["schema"] == {"store": len(store.MIGRATIONS), "usage": 1}
    assert out["size_bytes"] == sum(len(data) for _, data in before.values())
    assert json.dumps(out)


def test_info_sees_rows_still_in_the_wal(project):
    with store.open(usage) as st:
        assert _add(st, (1, "a"))
        assert store.cli(["info"])["tables"]["usage"] == 1


@pytest.mark.parametrize("damage, state", [(_truncate, "corrupt"), (_garbage, "corrupt"), (_newer_store, "newer")])
def test_info_names_the_problem_without_repairing(project, damage, state):
    _seed()
    damage(project / "crew.db")
    before = _tree(project)
    out = store.cli(["info"])
    assert (out["ok"], out["state"]) == (True, state) and out["reason"]
    assert _tree(project) == before


def _log(project, name, age_days, size=10):
    path = _write(project, f"logs/{name}", b"l" * size)
    at = time.time() - age_days * DAY
    os.utime(path, (at, at))
    return path


def test_prune_applies_the_retention(project):
    now = time.time()
    _seed((now - 181 * DAY, "too old"), (now - 179 * DAY, "kept"))
    old, recent = _log(project, "old.log", 15), _log(project, "recent.log", 13)
    checkpoint = _write(project, "checkpoints/c.json", b"{}")
    os.utime(checkpoint, (1, 1))
    out = store.cli(["prune"])
    assert out["ok"] is True and out["rows"] == {"usage": 1} and out["files"] == ["logs/old.log"]
    assert out["over_limit"] is False
    assert not old.exists() and recent.exists() and checkpoint.exists()
    with store.open(usage) as st:
        assert _who(st) == ["kept"]


def test_prune_goes_under_the_ceiling_oldest_first(project, monkeypatch):
    """Logs and replaced databases go before usage rows, which cannot be rebuilt."""
    now = time.time()
    _seed(*((now - day * DAY, "x" * 100_000 + str(day)) for day in range(1, 11)))
    _log(project, "oldest.log", 12, 200_000)
    _log(project, "newest.log", 0, 200_000)
    monkeypatch.setattr(store, "MAX_BYTES", 1_350_000)
    out = store.cli(["prune"])
    assert (out["ok"], out["files"], out["rows"], out["over_limit"]) == (True, ["logs/oldest.log"], {}, False)
    monkeypatch.setattr(store, "MAX_BYTES", 600_000)
    out = store.cli(["prune"])
    assert out["ok"] and out["files"] == ["logs/newest.log"] and out["over_limit"] is False
    assert out["size_after"] <= 600_000 < out["size_before"]
    with store.open(usage) as st:
        days = [int(w.lstrip("x")) for w in _who(st)]
    assert days == list(range(len(days), 0, -1)) and 4 <= len(days) <= 5
    assert out["rows"] == {"usage": 10 - len(days)}


def test_prune_gives_back_space_freed_by_the_modules(project, monkeypatch):
    with store.open(notes) as st:
        assert st.write(lambda db: db.execute("INSERT INTO note VALUES (?)", ("n" * 500_000,)))
        assert st.write(lambda db: db.execute("DELETE FROM note"))
    monkeypatch.setattr(store, "MAX_BYTES", 100_000)
    out = store.cli(["prune"])
    assert out["size_before"] > 500_000 and out["size_after"] < 100_000 and out["over_limit"] is False


def test_prune_of_a_locked_store_says_so(project, monkeypatch):
    _seed((1, "old"))
    monkeypatch.setattr(store, "WAIT_SEC", 0.2)
    with store.open(usage) as holder:
        outs = []
        assert holder.write(lambda db: outs.append(store.cli(["prune"])))
        assert outs[0]["ok"] is False and "locked" in outs[0]["error"] and outs[0]["rows"] == {}
        assert _who(holder) == ["old"]


def test_prune_does_not_hold_the_write_lock_for_one_scan_per_day(project, monkeypatch):
    now = time.time()
    _seed(*((now - i * DAY / 100, "x" * 100) for i in range(17_000)))  # 170 days
    rounds = []
    real = store._pages
    monkeypatch.setattr(store, "_pages", lambda db: rounds.append(1) or real(db))
    monkeypatch.setattr(store, "MAX_BYTES", (project / "crew.db").stat().st_size // 2)
    out = store.cli(["prune"])
    assert out["ok"] and out["over_limit"] is False
    assert 0.45 < out["rows"]["usage"] / 17_000 < 0.6  # no more than needed
    assert len(rounds) < 15


@pytest.mark.parametrize("ages", [
    [165 + i / 320 for i in range(1600)] + [i / 10 for i in range(100)],  # busy at first, quiet since
    [i / 10 for i in range(1700)] + [-20_000_000],                        # one date in milliseconds
    [100] * 1700,                                                         # all at once
], ids=["uneven", "wrong-date", "same-date"])
def test_prune_deletes_no_more_than_needed_whatever_the_dates(project, monkeypatch, ages):
    now = time.time()
    _seed(*((now - age * DAY, "x" * 1000) for age in ages))
    monkeypatch.setattr(store, "MAX_BYTES", int((project / "crew.db").stat().st_size * 0.85))
    out = store.cli(["prune"])
    if len(set(ages)) == 1:  # nothing older than the rest: all or none, so none
        assert out["over_limit"] is True and out["rows"] == {}
    else:
        assert out["over_limit"] is False and 0.1 < out["rows"]["usage"] / len(ages) < 0.25


def test_prune_of_a_store_purged_meanwhile_does_not_raise(project, monkeypatch):
    _seed()
    real = store._transaction
    emptied = []

    def transaction(db):  # the tables vanish between two steps of prune, as after a purge
        if not emptied:
            emptied.append(db.execute("DROP TABLE usage"))
            db.execute("DELETE FROM store_module")
        return real(db)
    monkeypatch.setattr(store, "_transaction", transaction)
    out = store.cli(["prune"])
    assert out["ok"] is True and out["rows"] == {}


def test_prune_keeps_the_rows_when_deleting_them_would_not_be_enough(project, monkeypatch):
    """Another module's data alone is above the ceiling: usage history is not sacrificed for nothing."""
    _seed((time.time() - 5 * DAY, "kept"))
    with store.open(notes) as st:
        assert st.write(lambda db: db.execute("INSERT INTO note VALUES (?)", ("n" * 500_000,)))
    monkeypatch.setattr(store, "MAX_BYTES", 100_000)
    out = store.cli(["prune"])
    assert out["ok"] and out["over_limit"] is True and out["rows"] == {}
    with store.open(usage) as st:
        assert _who(st) == ["kept"]


def test_prune_limits_the_logs_even_without_a_database(project, monkeypatch):
    for age in (1, 2, 3):
        _log(project, f"{age}.log", age, 1000)
    monkeypatch.setattr(store, "MAX_BYTES", 2500)
    out = store.cli(["prune"])
    assert (out["ok"], out["files"], out["over_limit"]) == (True, ["logs/3.log"], False)
    assert not (project / "crew.db").exists()


def test_prune_without_a_store_creates_nothing(project):
    assert store.cli(["prune"])["ok"] is True
    assert not project.exists()


def test_purge_needs_yes_and_deletes_only_the_local_folder(project):
    _seed()
    _log(project, "a.log", 1)
    other = _write(project.parent, "CLAUDE_BATCH.md", b"b")
    out = store.cli(["purge"])
    assert out["ok"] is False and "--yes" in out["error"] and (project / "crew.db").exists()
    assert store.cli(["purge", "--yes"])["ok"] is True
    assert not project.exists() and other.exists()
    assert store.cli(["purge", "--yes"])["ok"] is True  # nothing left: not an error


def _link(link, target):
    if os.name == "nt":  # a junction needs no privilege
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True,
                       stdin=subprocess.DEVNULL, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_purge_refuses_a_link(project, tmp_path):
    victim = _write(tmp_path, "victim é/crew.db", b"precious")
    _link(project, victim.parent)
    out = store.cli(["purge", "--yes"])
    assert out["ok"] is False and out["error"]
    assert victim.read_bytes() == b"precious"


def test_purge_does_not_follow_links_inside_the_folder(project, tmp_path):
    victim = _write(tmp_path, "victim é/a.log", b"precious")
    os.utime(victim, (1, 1))
    _seed()
    _link(project / "logs", victim.parent)
    assert store.cli(["prune"])["files"] == [] and victim.exists()
    assert store.cli(["purge", "--yes"])["ok"] is True
    assert victim.read_bytes() == b"precious" and not project.exists()


@pytest.mark.parametrize("other", ["crew", "crew/CLAUDE_CONTEXT", ".", "crew/.local/logs"])
def test_purge_refuses_any_other_path(project, other):
    _seed()
    _log(project, "a.log", 1)
    root = project.parent.parent
    before = _tree(root)
    assert store.purge(root / other, yes=True)["ok"] is False
    assert _tree(root) == before


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to delete an open file")
def test_purge_of_a_store_in_use_deletes_nothing(project):
    with store.open(usage) as st:
        assert _add(st, (1, "a"))
        _log(project, "a.log", 1)
        out = store.cli(["purge", "--yes"])
        assert out["ok"] is False and "use" in out["error"]
        assert (project / "logs" / "a.log").exists() and _who(st) == ["a"]
