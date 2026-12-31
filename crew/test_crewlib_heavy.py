# -*- coding: utf-8 -*-
"""Tests for crewlib/heavy.py: one heavy command at a time on the machine, and the results
recorded by tree state. Real processes and real Git repositories; every test has its own
"machine" (user folder), so the suite never waits for a run of the developer."""
import contextlib
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import time

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
import crew_hook as h  # noqa: E402
from crewlib import heavy  # noqa: E402
from test_crewlib_store import _git  # noqa: E402

WINDOWS = sys.platform == "win32"
PY = sys.executable


def _put(root, name, text):
    (root / name).write_bytes(text.encode("utf-8"))


@pytest.fixture(autouse=True)
def machine(tmp_path, monkeypatch):
    """User folder of an idle machine."""
    folder = tmp_path / "user"
    folder.mkdir()
    monkeypatch.setenv("USERPROFILE", str(folder))
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.delenv("CREW_HEAVY_RUN", raising=False)
    monkeypatch.setattr(heavy, "POLL_SEC", 0.05)
    return folder


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """Repository with one commit, copied by each test: Git starts slowly on Windows."""
    root = tmp_path_factory.mktemp("template")
    (root / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    _put(root, "a.py", "a = 1\n")
    _put(root, "uv.lock", "v1\n")
    _put(root, ".gitignore", "package-lock.json\n__pycache__/\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one")
    return root


@pytest.fixture
def project(template, tmp_path, monkeypatch):
    """Git repository with one commit, current folder and project of the engine."""
    root = tmp_path / "mon projét"
    shutil.copytree(template, root)
    monkeypatch.chdir(root)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    monkeypatch.setattr(h, "ROOT", root)
    monkeypatch.setattr(h, "MAIN_ROOT", root)
    return root


def _cli(*args, **kwargs):
    """`crew_tools.py heavy ...` in its own process."""
    return subprocess.Popen([PY, str(CREW / "crew_tools.py"), "heavy", *args], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)


def _until(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition never met"
        time.sleep(0.02)


def _exit_with(code):
    return [PY, "-c", f"import sys; sys.exit({code})"]


def _sleeper(mark, seconds=60):
    """Command that writes its process id in `mark`, then sleeps."""
    return [PY, "-c", "import os,sys,time,pathlib; p=pathlib.Path(sys.argv[1]); t=p.with_suffix('.t');"
                      "t.write_text(str(os.getpid())); t.replace(p); time.sleep(float(sys.argv[2]))", str(mark), str(seconds)]


def _gone(pid):
    return heavy.started(pid) is None


@contextlib.contextmanager
def _held(**changes):
    """The lock, held by a live process other than this one."""
    process = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"])
    try:
        info = {"pid": process.pid, "start": heavy.started(process.pid), "name": "suite", "folder": "other-project",
                "at": time.time(), **changes}
        assert heavy.acquire("other", info) is None
        yield process
    finally:
        process.kill()
        process.wait()


# --- exit status and output ---------------------------------------------------

@pytest.mark.parametrize("code", [0, 1, 2, 130])
def test_the_exit_status_comes_back_unchanged(project, code):
    assert heavy.run(_exit_with(code)) == code


def test_the_command_line_passes_output_and_status_through(project):
    script = "import sys; print('out é'.encode('utf-8')); print('err', file=sys.stderr); sys.exit(3)"
    p = _cli("run", "--name", "x", "--", PY, "-c", script, "--name", "a b")
    out, err = p.communicate(timeout=60)
    assert p.returncode == 3
    assert out.split() == repr("out é".encode("utf-8")).encode().split()  # nothing added, no JSON
    assert b"err" in err


def test_arguments_reach_the_command_without_a_shell(project, capfd):
    args = ["a b", "$HOME", "%PATH%", "*", "x&y", 'q"q', "--"]
    code = "import sys, json; print(json.dumps(sys.argv[1:]))"
    assert heavy.cli(["run", "--", PY, "-c", code, *args])["exit_code"] == 0
    assert json.loads(capfd.readouterr().out) == args


def test_command_not_found_is_127_without_waiting(project, capfd):
    with _held():
        assert heavy.run(["no-such-command-crew"], wait=30) == 127
    assert "no-such-command-crew" in capfd.readouterr().err


@pytest.mark.skipif(WINDOWS, reason="signals")
def test_death_by_signal_is_128_plus_the_signal(project):
    assert heavy.run([PY, "-c", "import os; os.kill(os.getpid(), 9)"]) == 137


@pytest.mark.skipif(not WINDOWS, reason="batch files")
def test_a_batch_file_runs_but_not_with_shell_characters(project, capfd):
    _put(project, "tool.cmd", "@echo got %1\r\n@exit /b 4\r\n")
    assert heavy.run([str(project / "tool.cmd"), "a"]) == 4
    assert "got a" in capfd.readouterr().out
    assert heavy.run([str(project / "tool.cmd"), "a&echo injected"]) == 126
    assert "injected" not in capfd.readouterr().out


@pytest.mark.parametrize("argv", [["run"], ["run", "pytest"], ["run", "--"], ["last"], ["run", "--wait", "nan", "--", "x"],
                                  ["run", "--wait", "-1", "--", "x"], []])
def test_a_wrong_command_line_is_refused(argv):
    with pytest.raises(SystemExit) as exc:
        heavy.cli(argv)
    assert exc.value.code


# --- the lock -----------------------------------------------------------------

def test_two_runs_started_together_never_overlap(project, tmp_path):
    log = tmp_path / "log"
    code = ("import sys,time; f=open(sys.argv[1],'a'); f.write(f'{time.time()} '); f.flush(); time.sleep(0.5);"
            "f.write(f'{time.time()}\\n')")
    runs = [_cli("run", "--", PY, "-c", code, f"{log}{i}") for i in range(3)]
    assert [r.wait(60) for r in runs] == [0, 0, 0]
    spans = sorted(tuple(map(float, pathlib.Path(f"{log}{i}").read_text().split())) for i in range(3))
    assert all(end <= start for (_, end), (start, _) in zip(spans, spans[1:]))


def test_the_lock_is_free_after_a_run_even_a_failed_one(project):
    assert heavy.run(_exit_with(1), wait=0) == 1
    assert heavy.run(_exit_with(0), wait=0) == 0


def test_wait_time_over_is_75_and_the_command_is_not_run(project, tmp_path, capfd):
    mark = tmp_path / "mark"
    with _held():
        assert heavy.run(_sleeper(mark, 0), wait=0.2) == 75
    assert not mark.exists()
    err = capfd.readouterr().err
    assert "suite" in err and "not run" in err


def test_waiting_says_who_holds_the_lock_once_then_every_minute(project, capfd, monkeypatch):
    with _held(at=time.time() - 185):
        heavy.run(_exit_with(0), wait=0.5)
        lines = [x for x in capfd.readouterr().err.splitlines() if "waiting" in x]
        assert len(lines) == 1
        assert "suite" in lines[0] and "other-project" in lines[0] and "3 min" in lines[0]
        monkeypatch.setattr(heavy, "REPEAT_SEC", 0.2)
        heavy.run(_exit_with(0), wait=0.7)
        assert 3 <= len([x for x in capfd.readouterr().err.splitlines() if "waiting" in x]) <= 5


def test_a_live_holder_is_never_robbed_whatever_its_age(project, monkeypatch):
    now = time.time()
    with _held():
        monkeypatch.setattr(heavy.time, "time", lambda: now + 2 * 3600)
        assert heavy.run(_exit_with(0), wait=0.2) == 75


def test_a_reused_process_id_does_not_keep_the_lock(project):
    with _held(start="another start time"):
        assert heavy.run(_exit_with(0), wait=0) == 0


def test_a_process_whose_start_time_is_unknown_counts_as_alive(project, monkeypatch):
    with _held():
        monkeypatch.setattr(heavy, "started", lambda pid: "")
        assert heavy.run(_exit_with(0), wait=0) == 75


def test_the_lock_stays_taken_while_the_command_of_a_dead_holder_runs(project):
    with _held() as alive:
        child = {"pid": alive.pid, "start": heavy.started(alive.pid)}
        heavy.release("other")
        assert heavy.acquire("orphan", {"pid": 2 ** 22 + 4, "start": "x", "name": "n", "folder": "f", "at": 0, "child": child}) is None
        assert heavy.run(_exit_with(0), wait=0) == 75


def test_killing_the_holder_frees_the_lock_and_stops_its_command(project, tmp_path):
    mark = tmp_path / "mark"
    holder = _cli("run", "--", *_sleeper(mark))
    _until(mark.exists)
    assert heavy.run(_exit_with(0), wait=0) == 75
    holder.kill()
    _until(_next_can_start, 5)
    if sys.platform in ("win32", "linux"):
        _until(lambda: _gone(int(mark.read_text())), 5)
    holder.communicate()


def _with_grandchild(mark):
    """Command whose work is done by a process it starts, like `npm test` or `uv run pytest`."""
    return [PY, "-c", "import subprocess,sys; subprocess.run(sys.argv[1:])", *_sleeper(mark)]


def _next_can_start():
    me = {"pid": os.getpid(), "start": heavy.started(os.getpid()), "name": "n", "folder": "f", "at": time.time()}
    return heavy.acquire("next", me) is None


STOPS = ["kill"] if WINDOWS else ["kill", "terminate", "interrupt"]


@pytest.mark.skipif(sys.platform not in ("win32", "linux"), reason="best effort elsewhere")
@pytest.mark.parametrize("stop", STOPS)
def test_the_lock_is_not_taken_over_while_a_grandchild_works(project, tmp_path, stop):
    mark = tmp_path / "mark"
    holder = _cli("run", "--", *_with_grandchild(mark))
    _until(mark.exists)
    if stop == "interrupt":  # sent to the holder alone: the command does not see it
        holder.send_signal(signal.SIGINT)
    else:
        getattr(holder, stop)()
    _until(_next_can_start, 5 + (heavy.GRACE_SEC + 2 if stop == "interrupt" else 0))
    _until(lambda: _gone(int(mark.read_text())), 1)
    holder.communicate()
    if stop == "terminate":
        assert holder.returncode == 128 + signal.SIGTERM


@pytest.mark.skipif(not WINDOWS, reason="protected processes")
def test_the_start_time_of_a_protected_process_is_known(project):
    assert heavy.started(4)  # System: cannot be opened by a normal user
    dead = {"pid": 4, "start": "another start time", "name": "n", "folder": "f", "at": 0}
    assert heavy.acquire("dead", dead) is None
    assert heavy.run(_exit_with(0), wait=0) == 0


def test_a_scan_too_slow_to_answer_does_not_free_the_lock(project, monkeypatch):
    def slow(_token):
        raise subprocess.TimeoutExpired("ps", 10)
    monkeypatch.setattr(heavy, "WINDOWS", False)
    monkeypatch.setattr(heavy, "_marked", slow)
    assert heavy._stop_marked("token") is False


def test_a_corrupt_lock_file_is_named(project, machine, capfd):
    (machine / ".crew-mates").mkdir()
    (machine / ".crew-mates" / "heavy.db").write_bytes(b"not a database" * 100)
    assert heavy.run(_exit_with(0), wait=0) == 75
    err = capfd.readouterr().err
    assert "heavy.db" in err and "delete" in err


def test_a_background_process_left_by_the_command_survives_and_does_not_hold_the_lock(project, tmp_path):
    mark = tmp_path / "mark"
    leave = ("import subprocess,sys; n=subprocess.DEVNULL;"
             "subprocess.Popen(sys.argv[1:], stdin=n, stdout=n, stderr=n)")
    assert _cli("run", "--", PY, "-c", leave, *_sleeper(mark, 120)).wait(60) == 0
    _until(mark.exists)
    pid = int(mark.read_text())
    try:
        assert heavy.run(_exit_with(0), wait=0) == 0
        assert not _gone(pid)
    finally:
        os.kill(pid, signal.SIGTERM)


def test_a_nested_run_starts_directly(project):
    inner = [PY, str(CREW / "crew_tools.py"), "heavy", "run", "--wait", "0", "--", *_exit_with(5)]
    assert heavy.run(inner, wait=0) == 5


def test_a_leftover_nested_marker_does_not_bypass_the_lock(project, monkeypatch):
    monkeypatch.setenv("CREW_HEAVY_RUN", "finished long ago")
    with _held():
        assert heavy.run(_exit_with(0), wait=0) == 75


def test_an_unusable_lock_never_runs_the_command(project, machine, tmp_path, capfd):
    (machine / ".crew-mates").write_text("a file, not a folder")
    mark = tmp_path / "mark"
    assert heavy.run(_sleeper(mark, 0), wait=0) == 75
    assert not mark.exists() and "lock" in capfd.readouterr().err


# --- interruption ---------------------------------------------------------------

INTERRUPT = signal.CTRL_C_EVENT if WINDOWS else signal.SIGINT


def _interrupt(tmp_path, command):
    """Ctrl+C on a run in a console (Windows) or process group of its own; its exit status."""
    # A shell may have started the tests with Ctrl+C disabled, which is inherited: enable it again.
    code = ("import ctypes,os,signal,subprocess,sys,time,pathlib\n"
            "if os.name == 'nt': ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)\n"
            "p=subprocess.Popen(sys.argv[2:])\n"
            "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(0.02)\n"
            "time.sleep(0.3)\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            f"os.kill(0, {int(INTERRUPT)})\n"
            "sys.exit(p.wait(30) & 0xFF)\n")
    flags = {"creationflags": subprocess.CREATE_NEW_CONSOLE} if WINDOWS else {"start_new_session": True}
    if WINDOWS:
        info = subprocess.STARTUPINFO()
        info.dwFlags, info.wShowWindow = subprocess.STARTF_USESHOWWINDOW, 0
        flags["startupinfo"] = info
    argv = [PY, "-c", code, str(tmp_path / "mark"), PY, str(CREW / "crew_tools.py"), "heavy", "run", "--", *command]
    return subprocess.run(argv, timeout=60, **flags).returncode


def test_ctrl_c_stops_the_command_and_frees_the_lock(project, tmp_path):
    assert _interrupt(tmp_path, _sleeper(tmp_path / "mark")) == 130
    assert _gone(int((tmp_path / "mark").read_text()))
    assert heavy.run(_exit_with(0), wait=0) == 0


def test_ctrl_c_keeps_the_status_chosen_by_the_command(project, tmp_path):
    code = ("import sys,time,pathlib\ntry:\n pathlib.Path(sys.argv[1]).write_text('x'); time.sleep(60)\n"
            "except KeyboardInterrupt: sys.exit(2)")
    assert _interrupt(tmp_path, [PY, "-c", code, str(tmp_path / "mark")]) == 2


def test_a_command_that_ignores_the_interruption_is_killed(project, tmp_path, monkeypatch):
    monkeypatch.setattr(heavy, "GRACE_SEC", 0.2)
    mark = tmp_path / "mark"

    def interrupted(_command):
        _until(mark.exists)
        raise KeyboardInterrupt
    monkeypatch.setattr(heavy._Command, "_wait", interrupted)
    assert heavy.run(_with_grandchild(mark)) == 130
    _until(lambda: _gone(int(mark.read_text())), 5)
    assert heavy.acquire("next", {"pid": os.getpid(), "start": ""}) is None


def test_an_interruption_right_after_the_start_leaves_time_to_the_command(project, monkeypatch):
    def interrupted(_token, _info):
        raise KeyboardInterrupt
    monkeypatch.setattr(heavy, "_update", interrupted)
    monkeypatch.setattr(heavy, "GRACE_SEC", 30)
    assert heavy.run([PY, "-c", "import sys,time; time.sleep(0.5); sys.exit(7)"]) == 7


# --- priority -------------------------------------------------------------------

def test_low_priority_lowers_the_priority_of_the_command(project, capfd):
    if WINDOWS:
        code = ("import ctypes; k=ctypes.windll.kernel32; k.GetCurrentProcess.restype=ctypes.c_void_p;"
                "k.GetPriorityClass.argtypes=[ctypes.c_void_p]; print(k.GetPriorityClass(k.GetCurrentProcess()))")
        expected = subprocess.BELOW_NORMAL_PRIORITY_CLASS
    else:
        code, expected = "import os; print(os.nice(0))", min(os.nice(0) + 10, 19)
    assert heavy.cli(["run", "--low-priority", "--", PY, "-c", code])["exit_code"] == 0
    assert int(capfd.readouterr().out) == expected


# --- results by tree state --------------------------------------------------------

PASS = _exit_with(0)


def _valid(command=PASS):
    out = heavy.cli(["last", "--", *command])
    assert out["ok"] is True
    assert out["valid"] or "no valid result" in out["message"]
    return out["valid"]


def test_a_pass_is_valid_for_the_same_state_and_command_only(project):
    assert not _valid()
    heavy.run(PASS)
    assert _valid()
    assert not _valid(PASS + ["more"])


@pytest.mark.parametrize("path", ["a.py", "new.txt", "uv.lock", "package-lock.json"])  # the last one is ignored by Git
def test_a_changed_file_makes_the_result_invalid(project, path):
    heavy.run(PASS)
    _put(project, path, "changed\n")
    assert not _valid()


def test_a_deleted_file_makes_the_result_invalid_until_it_is_back(project):
    heavy.run(PASS)
    text = (project / "a.py").read_bytes()
    (project / "a.py").unlink()
    assert not _valid()
    (project / "a.py").write_bytes(text)
    assert _valid()


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_a_change_that_git_was_told_to_hide_makes_the_result_invalid(project, flag, staged):
    if staged:
        _put(project, "a.py", "a = 1.5\n")
        _git(project, "add", "a.py")
    _git(project, "update-index", flag, "a.py")
    heavy.run(PASS)
    assert _valid()
    _put(project, "a.py", "a = 2\n")
    assert not _valid()


@pytest.mark.skipif(WINDOWS, reason="no executable bit")
def test_the_executable_bit_of_a_changed_file_counts(project):
    _put(project, "a.py", "a = 2\n")
    heavy.run(PASS)
    (project / "a.py").chmod(0o755)
    assert not _valid()


def test_a_rebuilt_virtual_environment_makes_the_result_invalid(project):
    folder = project / ".git" / "venv" / "bin"  # out of the tree, like an ignored .venv
    folder.mkdir(parents=True)
    program = folder / ("tool.cmd" if WINDOWS else "tool")
    program.write_text("@exit /b 0\n" if WINDOWS else "#!/bin/sh\nexit 0\n")
    program.chmod(0o755)
    (folder.parent / "pyvenv.cfg").write_text("version = 3.11.9")
    assert heavy.run([str(program)]) == 0
    assert _valid([str(program)])
    (folder.parent / "pyvenv.cfg").write_text("version = 3.13.0")
    assert not _valid([str(program)])


def test_a_new_commit_makes_the_result_invalid(project):
    heavy.run(PASS)
    _git(project, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "two", "--allow-empty")
    assert not _valid()


def test_another_interpreter_makes_the_result_invalid(project, monkeypatch):
    heavy.run(PASS)
    monkeypatch.setattr(heavy.sys, "version", "4.0")
    assert not _valid()


def test_another_folder_is_another_command(project, monkeypatch):
    heavy.run(PASS)
    (project / "sub").mkdir()
    monkeypatch.chdir(project / "sub")
    assert not _valid()


def test_the_latest_result_for_a_state_wins(project, tmp_path):
    flaky = [PY, "-c", "import pathlib,sys; sys.exit(pathlib.Path(sys.argv[1]).exists())", str(tmp_path / "fail")]
    heavy.run(flaky)
    assert _valid(flaky)
    (tmp_path / "fail").touch()
    heavy.run(flaky)
    assert not _valid(flaky)


def test_a_tree_changed_during_the_run_gives_no_result(project, capfd):
    command = [PY, "-c", "open('a.py', 'w').write('b = 2')"]
    assert heavy.run(command) == 0
    assert "changed during the run" in capfd.readouterr().err
    assert not _valid(command)


def test_last_on_an_unknown_command_says_so(project):
    out = heavy.last(["no-such-command-crew"])
    assert not out["valid"] and "command not found" in out["message"]


def test_last_never_runs_the_command(project, tmp_path):
    heavy.cli(["last", "--", *_sleeper(tmp_path / "mark", 0)])
    assert not (tmp_path / "mark").exists()


def test_outside_a_git_checkout_the_command_runs_without_a_recorded_result(project, tmp_path, monkeypatch):
    (tmp_path / "plain").mkdir()
    monkeypatch.chdir(tmp_path / "plain")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert heavy.run(PASS) == 0
    assert not _valid()


def test_a_crew_folder_that_is_not_a_crew_project_is_left_alone(project, capfd):
    """A repository may have a `crew` package of its own."""
    shutil.rmtree(project / "crew" / "CLAUDE_CONTEXT")
    assert heavy.run(PASS) == 0
    assert "no crew project" in capfd.readouterr().err
    assert not _valid()
    assert list((project / "crew").iterdir()) == []


def test_a_failure_to_record_never_changes_the_exit_status(project, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("store")
    monkeypatch.setattr(heavy.store, "open", broken)
    assert heavy.run(_exit_with(3)) == 3
    assert heavy.run(PASS) == 0


def test_the_command_line_is_not_stored(project):
    secret = "hunter2-token"
    heavy.run(PASS + [secret])
    files = [p for p in (project / "crew" / ".local").iterdir() if p.is_file()]
    assert files and not any(secret.encode() in p.read_bytes() for p in files)


@pytest.mark.parametrize("name", [None, "NoDefaultCurrentDirectoryInExePath", "NODEFAULTCURRENTDIRECTORYINEXEPATH"])
def test_the_command_gets_the_environment_of_the_user(project, name):
    """The engine protects its own calls with this variable; `build.bat` of the current folder must still start.
    Outside Windows each spelling is a variable of its own."""
    upper = "NODEFAULTCURRENTDIRECTORYINEXEPATH"
    env = {k: v for k, v in os.environ.items() if k.upper() != upper}
    code = f"import json, os, pathlib; pathlib.Path('seen').write_text(json.dumps({{k: v for k, v in os.environ.items() if k.upper() == '{upper}'}}))"
    _cli("run", "--", PY, "-c", code, env={**env, **({name: "yes"} if name else {})}).communicate(timeout=60)
    assert json.loads((project / "seen").read_text()) == ({upper if WINDOWS else name: "yes"} if name else {})


@pytest.mark.skipif(not WINDOWS, reason="only Windows starts a program of the current folder by its name")
def test_a_script_of_the_current_folder_is_still_found(project):
    _put(project, "build.bat", "@echo built> seen\r\n")
    env = {k: v for k, v in os.environ.items() if k.upper() != "NODEFAULTCURRENTDIRECTORYINEXEPATH"}
    process = _cli("run", "--", "build.bat", env=env)
    assert process.communicate(timeout=60) and process.returncode == 0
    assert (project / "seen").read_text().strip() == "built"
