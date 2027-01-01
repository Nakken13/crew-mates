# -*- coding: utf-8 -*-
"""One heavy command (full test suite, build) at a time on the machine, whatever the project.

    crew_tools.py heavy run [--name suite] [--wait 600] [--low-priority] -- python -m pytest
    crew_tools.py heavy last -- python -m pytest

`run` passes the command's output and exit status through, and prints its own messages on stderr.
Its own statuses: 75 lock not obtained (command not run), 126 cannot be started, 127 not found, 130
interrupted. Voluntary: nothing forces a command to go through it.

The lock is a row in the home folder: who holds it, by process id and start time. It is free as soon as
the holder and its command are gone, and never because of its age. What a killed holder leaves running is
stopped: by the system on Windows (job object), elsewhere by the next run, which finds it by the variable
CREW_HEAVY_RUN in its environment (a program that drops it, `env -i` or tox by default, escapes).

`last` tells whether the latest result of the same command, on the same tree and environment, is a pass;
it never runs nor skips anything.
"""
import argparse
import contextlib
import hashlib
import json
import math
import os
import pathlib
import platform
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid

import crewlib
from crewlib import gitstate, store

WAIT_SEC = 600.0
POLL_SEC = 0.5 if sys.platform in ("win32", "linux") else 2  # elsewhere each look starts a `ps`
REPEAT_SEC = 60
GRACE_SEC = 5  # after Ctrl+C, for the command to stop by itself
KILL_SEC = 10  # for the system to end killed processes
NOT_OBTAINED, CANNOT_START, NOT_FOUND, INTERRUPTED = 75, 126, 127, 130
MARK = "CREW_HEAVY_RUN"  # in the command's environment: tokens of the runs it is part of, outermost first
LOCK_FILES = ("uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock", "requirements.txt", "package-lock.json",
              "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb", "Cargo.lock", "go.sum",
              "Gemfile.lock", "composer.lock", "gradle.lockfile")
WINDOWS = sys.platform == "win32"


def _say(message):
    print(f"heavy: {message}", file=sys.stderr, flush=True)


# --- processes ----------------------------------------------------------------

if WINDOWS:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.restype = _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    _k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _k32.GetProcessTimes.argtypes = (wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4)
    _k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _k32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _k32.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
    _ntdll = ctypes.WinDLL("ntdll")
    _resume = _ntdll.NtResumeProcess
    _resume.argtypes = (wintypes.HANDLE,)
    _ntdll.NtQuerySystemInformation.argtypes = (ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG))
    _ntdll.NtQuerySystemInformation.restype = wintypes.ULONG

    _CREATE_SUSPENDED = 0x4
    _QUERY_AND_WAIT = 0x1000 | 0x100000  # PROCESS_QUERY_LIMITED_INFORMATION, SYNCHRONIZE
    _NO_SUCH_PROCESS = 87  # ERROR_INVALID_PARAMETER
    _WAIT_TIMEOUT = 0x102
    _KILL_ON_CLOSE = 0x2000
    _PROCESSES, _TOO_SMALL = 5, 0xC0000004  # SystemProcessInformation, STATUS_INFO_LENGTH_MISMATCH
    _ACCOUNTING, _EXTENDED_LIMITS = 1, 9

    class _JobLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", wintypes.DWORD),
                    ("min_set", ctypes.c_size_t), ("max_set", ctypes.c_size_t), ("active", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
                    ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

    class _JobAccounting(ctypes.Structure):  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        _fields_ = [("times", ctypes.c_int64 * 4), ("faults", wintypes.DWORD), ("total", wintypes.DWORD),
                    ("active", wintypes.DWORD), ("terminated", wintypes.DWORD)]

    class _ProcessEntry(ctypes.Structure):  # start of SYSTEM_PROCESS_INFORMATION
        _fields_ = [("next", wintypes.ULONG), ("threads", wintypes.ULONG), ("reserved", ctypes.c_int64 * 3),
                    ("created", ctypes.c_int64), ("user", ctypes.c_int64), ("kernel", ctypes.c_int64),
                    ("name_length", wintypes.USHORT), ("name_size", wintypes.USHORT), ("name", ctypes.c_void_p),
                    ("priority", ctypes.c_long), ("pid", ctypes.c_size_t)]


def _windows_listed(pid):
    """Start time from the list of processes, which includes those that this user may not open."""
    size = wintypes.ULONG(1 << 20)
    while True:
        buffer = ctypes.create_string_buffer(size.value)
        status = _ntdll.NtQuerySystemInformation(_PROCESSES, buffer, len(buffer), ctypes.byref(size))
        if status != _TOO_SMALL:
            break
        size.value = max(size.value, len(buffer)) + (1 << 16)  # processes start meanwhile
    if status:
        return ""
    offset = 0
    while True:
        entry = _ProcessEntry.from_buffer(buffer, offset)
        if entry.pid == pid:
            return str(entry.created)
        if not entry.next:
            return None
        offset += entry.next


def _windows_started(pid):
    handle = _k32.OpenProcess(_QUERY_AND_WAIT, False, pid)
    if not handle:
        return None if ctypes.get_last_error() == _NO_SUCH_PROCESS else _windows_listed(pid)
    try:
        if _k32.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT:
            return None  # ended, kept visible by an open handle
        times = [wintypes.FILETIME() for _ in range(4)]
        if not _k32.GetProcessTimes(handle, *map(ctypes.byref, times)):
            return ""
        return str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)
    finally:
        _k32.CloseHandle(handle)


def _linux_started(pid):
    try:
        text = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    fields = text.rpartition(")")[2].split()  # the name before it may hold spaces and parentheses
    if fields[0] in "ZX":
        return None
    boot = pathlib.Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    return f"{boot} {fields[19]}"  # clock ticks since the boot


def _ps_started(pid):
    r = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, timeout=10, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    state, _, start = r.stdout.strip().partition(" ")
    if not state and not r.stderr.strip():
        return None
    return None if state.startswith("Z") else start.strip()


def started(pid):
    """Start time of a running process as an opaque text, "" when it cannot be read, None when
    there is no such process. Id and start time together designate one process."""
    try:
        if WINDOWS:
            return _windows_started(pid)
        return _linux_started(pid) if sys.platform == "linux" else _ps_started(pid)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return ""  # doubt: never rob a holder


def _identity(pid):
    return {"pid": pid, "start": started(pid) or ""}


def _alive(process):
    now = started(process["pid"])
    return now is not None and (not now or not process["start"] or now == process["start"])


def _marked(token):
    """POSIX: ids of the running processes started by the run `token`, at any depth."""
    if sys.platform == "linux":
        for entry in pathlib.Path("/proc").iterdir():
            if entry.name.isdigit():
                with contextlib.suppress(OSError):  # ended, or another user's
                    if token.encode() in (entry / "environ").read_bytes():
                        yield int(entry.name)
    else:  # macOS hides the environment of the system's own programs: best effort
        r = subprocess.run(["ps", "-axEww", "-o", "pid=,command="], stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=10)
        for line in r.stdout.splitlines():
            if token.encode() in line:
                yield int(line.split()[0])


def _stop_marked(token):
    """Kill what is left of a run, False if something may still be ending. On Windows the job does it."""
    if WINDOWS:
        return True
    found = False
    try:
        for pid in _marked(token):
            if pid != os.getpid():
                found = True
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
    except subprocess.TimeoutExpired:
        return False  # doubt: ask again
    except (OSError, ValueError):
        pass  # no list of processes on this system: asking again would never help
    return not found


class _Stopped(KeyboardInterrupt):
    """SIGTERM or SIGHUP: unlike Ctrl+C in a terminal, the command did not receive it."""


@contextlib.contextmanager
def _stop_signals():
    """Turn the signals that would end this process at once into an exception. Only the first one:
    the cleanup it starts must not be interrupted by the next."""
    caught = {}

    def handler(number, _frame):
        for each in caught:
            signal.signal(each, signal.SIG_IGN)
        raise _Stopped(number)
    try:
        for name in () if WINDOWS else ("SIGTERM", "SIGHUP"):
            number = getattr(signal, name)
            if signal.getsignal(number) is signal.SIG_DFL:  # `nohup` ignores SIGHUP: respected
                caught[number] = signal.signal(number, handler)
        yield
    finally:
        for number, previous in caught.items():
            signal.signal(number, previous)


class _Command:
    """The running command. If this process is killed, the system stops the command: with its descendants
    on Windows (job object), itself only on Linux, not at all elsewhere. `acquire` stops the rest."""

    def __init__(self, argv, token, marks, low_priority):
        self._job, self._token = None, token
        env = {**crewlib.user_environ(), MARK: marks}
        if WINDOWS:
            flags = _CREATE_SUSPENDED | (subprocess.BELOW_NORMAL_PRIORITY_CLASS if low_priority else 0)
            self.process = subprocess.Popen(argv, env=env, creationflags=flags)
            try:  # suspended until it is in the job: no descendant can escape
                self._job = _k32.CreateJobObjectW(None, None)
                self._limit(_KILL_ON_CLOSE)
                if not _k32.AssignProcessToJobObject(self._job, int(self.process._handle)):
                    self.close()
            finally:
                _resume(int(self.process._handle))
        else:
            self.process = subprocess.Popen(argv, env=env, preexec_fn=self._before_exec(low_priority))

    @staticmethod
    def _before_exec(low_priority):
        prctl = None
        if sys.platform == "linux":
            with contextlib.suppress(ImportError, OSError, AttributeError):
                import ctypes
                prctl = ctypes.CDLL(None).prctl

        def prepare():
            if prctl:
                prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
            if low_priority:
                os.nice(10)
        return prepare if prctl or low_priority else None

    def _limit(self, flags):
        limits = _JobLimits(flags=flags)
        _k32.SetInformationJobObject(self._job, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits))

    def _wait(self):
        while True:  # Windows: a wait without a limit would not see Ctrl+C
            with contextlib.suppress(subprocess.TimeoutExpired):
                return self.process.wait(0.5 if WINDOWS else None)

    def _kill(self):
        if self._job:
            # Not `process.kill()`: it takes a process that is still ending for an ended one.
            _k32.TerminateJobObject(self._job, INTERRUPTED)

            def over():
                return not self._active()
        else:
            self.process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired, KeyboardInterrupt):
                self.process.wait(2)
            self.process.kill()

            def over():
                return _stop_marked(self._token)
        deadline = time.monotonic() + KILL_SEC
        while not over() and time.monotonic() < deadline:
            time.sleep(0.01)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(KILL_SEC)

    def _active(self):
        """Number of processes of the job that have not ended."""
        accounting = _JobAccounting()
        _k32.QueryInformationJobObject(self._job, _ACCOUNTING, ctypes.byref(accounting), ctypes.sizeof(accounting), None)
        return accounting.active

    def finish(self, on_start=lambda: None):
        """Call `on_start`, wait, return (exit status, interrupted). After Ctrl+C, which the command received too, its own status
        if it stops in time."""
        try:
            on_start()
            return _status(self._wait()), False
        except KeyboardInterrupt as exc:
            _say("interrupted, stopping the command")
            try:
                if isinstance(exc, _Stopped):
                    return 128 + exc.args[0], True
                return _status(self.process.wait(GRACE_SEC)), True
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                return INTERRUPTED, True
            finally:
                self._kill()

    def close(self):
        if self._job:
            self._limit(0)  # what the command left in the background on purpose goes on
            _k32.CloseHandle(self._job)
            self._job = None


def _status(code):
    if code == 0xC000013A:  # Windows: ended by Ctrl+C
        return INTERRUPTED
    if code < 0:
        return 128 - code  # ended by a signal
    return code - 2 ** 32 if code >= 2 ** 31 else code  # same 32 bits, accepted by sys.exit


# --- the lock -------------------------------------------------------------------

def _lock_file():
    # Not in AppData: Windows gives the Python of the Microsoft Store a private copy of it.
    return pathlib.Path.home() / ".crew-mates" / "heavy.db"


@contextlib.contextmanager
def _lock_row():
    """Connection in a transaction that excludes every other process. The row is JSON: engines of
    different versions share this file, a field can be added without a migration."""
    path = _lock_file()
    path.parent.mkdir(exist_ok=True)
    with contextlib.closing(store._connect(path, 30)) as db, store._transaction(db):
        db.execute("CREATE TABLE IF NOT EXISTS holder(one INTEGER PRIMARY KEY CHECK(one = 1), token TEXT, info TEXT)")
        yield db


def _holder(db):
    """(token, info) of the run recorded as holding the lock, None when there is none."""
    row = db.execute("SELECT token, info FROM holder").fetchone()
    return row and (row[0], json.loads(row[1]))


def acquire(token, info):
    """None once `token` holds the lock, else the `info` of the current holder."""
    with _lock_row() as db:
        holder = _holder(db)
        if holder:
            held_by, theirs = holder
            # A dead holder: its work must be over too, else two heavy commands would overlap.
            if _alive(theirs) or not _stop_marked(held_by) or ("child" in theirs and _alive(theirs["child"])):
                return theirs
        db.execute("INSERT OR REPLACE INTO holder VALUES (1, ?, ?)", (token, json.dumps(info)))
        return None


def _update(token, info):
    with _lock_row() as db:
        db.execute("UPDATE holder SET info = ? WHERE token = ?", (json.dumps(info), token))


def release(token):
    with _lock_row() as db:
        db.execute("DELETE FROM holder WHERE token = ?", (token,))


def _inside(marks):
    """This process was started by the run that holds the lock now."""
    if not marks:
        return False
    with _lock_row() as db:
        holder = _holder(db)
    return holder is not None and holder[0] == marks.split(":")[0] and _alive(holder[1])


def _duration(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min"


def _describe(info):
    return f"`{info['name']}` in {info['folder']}, started {_duration(time.time() - info['at'])} ago"


def _obtain(token, info, wait):
    """True once the lock is held, False when the wait time is over."""
    begin, said = time.monotonic(), -math.inf
    while True:
        holder = acquire(token, info)
        if holder is None:
            return True
        now = time.monotonic()
        left = begin + wait - now
        if left <= 0:
            _say(f"lock still held after {_duration(wait)}: {_describe(holder)}. Command not run")
            return False
        if now - said >= REPEAT_SEC:
            _say(f"waiting for {_describe(holder)}")
            said = now
        time.sleep(min(POLL_SEC, left))


# --- results by tree state --------------------------------------------------------

def tables():
    # Fingerprints only: a command line may hold a secret.
    return store.Tables("heavy", [[
        "CREATE TABLE heavy_run(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, name TEXT NOT NULL,"
        " command TEXT NOT NULL, tree TEXT NOT NULL, env TEXT NOT NULL, status INTEGER NOT NULL, seconds REAL NOT NULL)",
        "CREATE INDEX heavy_run_command ON heavy_run(command, id)",
    ]], {"heavy_run": "at"})


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8", "backslashreplace")).hexdigest()


def _top(cwd):
    """Root of the checkout that holds `cwd`, None outside."""
    return next((f for f in (cwd, *cwd.parents) if (f / ".git").exists()), None)


def _file_digest(path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _program_state(program):
    """What tells that a program was replaced in place, e.g. by a virtual environment built again."""
    path = pathlib.Path(program)
    try:
        info = path.stat()
        version = [info.st_size, info.st_mtime_ns]
    except OSError:
        version = None
    return [program, version, _file_digest(path.parent / "pyvenv.cfg"), _file_digest(path.parent.parent / "pyvenv.cfg")]


def _fingerprint(argv, program):
    """({command, tree, env}, None), or (None, reason) when the state of the tree cannot be told."""
    cwd = pathlib.Path.cwd().resolve()
    top = _top(cwd)
    if top is None:
        return None, f"not a Git checkout: {cwd}"
    state = gitstate.snapshot(top)
    if not state["ok"]:
        return None, state["reason"]
    blobs = gitstate._hash_files(top, state["dirty"])  # not `blobs()`, which lists the whole tree
    flags = gitstate._out(top, "ls-files", "-v", "-z")
    if flags is None:
        return None, "Git cannot list the files"
    dirty = {}
    for name in state["dirty"]:
        path = top / name
        if name in blobs:
            dirty[name] = [blobs[name], not WINDOWS and os.access(path, os.X_OK)]
        elif path.is_symlink():
            dirty[name] = f"link {os.readlink(path)}"
        elif os.path.lexists(path):
            return None, f"Git gives no content id for {name}"
        else:
            dirty[name] = None
    for entry in filter(None, os.fsdecode(flags).split("\0")):
        if entry[0] == "S" or entry[0].islower():  # skip-worktree, assume-unchanged: Git hides their changes
            dirty[entry[2:]] = _file_digest(top / entry[2:])
    # Named here because Git may ignore them. The tracked ones of other folders are in the tree.
    folders = [f for f in (cwd, *cwd.parents) if f == top or top in f.parents]
    locks = {f"{folder.relative_to(top).as_posix()}/{name}": _file_digest(folder / name)
             for folder in folders for name in LOCK_FILES}
    # `platform.platform()` starts a process on Windows; `sys.version` names the architecture there.
    system = list(sys.getwindowsversion()) if WINDOWS else [platform.platform(), platform.machine()]
    return {"command": _digest([argv, os.path.relpath(cwd, top)]), "tree": _digest([state["head"], dirty]),
            "env": _digest([_program_state(program), sys.version, system, locks])}, None


def _recordable(argv, program):
    try:
        if not crewlib.has_project():  # the store would refuse the result: spare the snapshot of the tree
            return None, f"no crew project in {crewlib.main_root()}"
        return _fingerprint(argv, program)
    except Exception as exc:  # recording is a bonus: it never prevents a run
        return None, f"{type(exc).__name__}: {exc}"


def _record(before, argv, program, name, status, begin):
    marks, reason = before
    if marks is not None:
        after, reason = _recordable(argv, program)
        if after is not None and after != marks:
            reason = "the tree changed during the run"
    if reason is None:
        now = time.time()
        row = (now, name, marks["command"], marks["tree"], marks["env"], status, now - begin)
        try:
            with store.open(tables) as st:
                if not st.write(lambda db: db.execute(
                        "INSERT INTO heavy_run(at, name, command, tree, env, status, seconds) VALUES (?,?,?,?,?,?,?)", row)):
                    reason = st.reason
        except Exception as exc:  # the command has run: its status matters more
            reason = f"{type(exc).__name__}: {exc}"
    if reason:
        _say(f"result not recorded: {reason}")


# --- commands ---------------------------------------------------------------------

def _program(name):
    """Full path of a command, None when not found."""
    # As for the user, the current folder counts on Windows: Python 3.12 obeys the variable of crewlib/__init__.py
    path = os.pathsep.join((".", os.environ.get("PATH", ""))) if WINDOWS and crewlib.GUARD_ADDED else None
    found = shutil.which(name, path=path)
    return found and os.path.abspath(found)


def _refused(program, argv):
    """Windows runs a batch file through its shell, which would interpret these characters."""
    if WINDOWS and program.lower().endswith((".bat", ".cmd")):
        return next((a for a in argv[1:] if set(a) & set('"%&|<>^!\r\n')), None)
    return None


def _execute(argv, program, name, low_priority, token, outer, info):
    before, begin = _recordable(argv, program), time.time()
    try:
        command = _Command([program, *argv[1:]], token, f"{outer}:{token}" if outer else token, low_priority)
    except (OSError, ValueError) as exc:
        _say(f"cannot start {argv[0]}: {exc}")
        return CANNOT_START

    def publish():
        if info is not None:
            try:
                _update(token, {**info, "child": _identity(command.process.pid)})
            except (sqlite3.Error, OSError) as exc:
                _say(f"lock not updated: {exc}")
    try:
        status, interrupted = command.finish(publish)
    except BaseException:
        command._kill()
        raise
    finally:
        command.close()
    if not interrupted:
        _record(before, argv, program, name, status, begin)
    return status


def run(argv, name=None, wait=WAIT_SEC, low_priority=False):
    """Run a command under the lock and return its exit status."""
    program = _program(argv[0])
    if program is None:
        _say(f"command not found: {argv[0]}")
        return NOT_FOUND
    refused = _refused(program, argv)
    if refused is not None:
        _say(f"{argv[0]} is a batch file: the Windows shell would interpret the argument {refused!r}")
        return CANNOT_START
    name = name or pathlib.Path(program).stem
    token = uuid.uuid4().hex
    try:
        with _stop_signals():
            return _run_locked(argv, program, name, wait, low_priority, token)
    except _Stopped as exc:
        return 128 + exc.args[0]
    except KeyboardInterrupt:
        return INTERRUPTED


def _run_locked(argv, program, name, wait, low_priority, token):
    outer, info, cwd = os.environ.get(MARK), None, pathlib.Path.cwd()
    try:
        try:
            if not _inside(outer):
                outer = None
                info = {**_identity(os.getpid()), "name": name, "folder": (_top(cwd) or cwd).name, "at": time.time()}
                if not _obtain(token, info, wait):
                    return NOT_OBTAINED
        except (sqlite3.Error, OSError, ValueError) as exc:
            _say(f"lock unavailable: {exc}. Command not run. If {_lock_file()} is damaged, delete it"
                 " when no heavy command is running")
            return NOT_OBTAINED
        return _execute(argv, program, name, low_priority, token, outer, info)
    finally:  # also when interrupted just after the lock was obtained
        with contextlib.suppress(sqlite3.Error, OSError):  # free anyway once this process has ended
            release(token)


def last(argv):
    """Latest result of a command on the current tree and environment; `valid` when it is a pass."""
    program = _program(argv[0])
    marks, reason = _recordable(argv, program) if program else (None, f"command not found: {argv[0]}")
    rows = None
    if marks is not None:
        with store.open(tables) as st:
            rows = st.read("SELECT at, status, seconds, tree, env FROM heavy_run WHERE command = ? ORDER BY id DESC",
                           (marks["command"],))
            reason = st.reason
    same = next((r for r in rows or () if r[3:] == (marks["tree"], marks["env"])), None)
    if same is None:
        if rows:
            reason = "the files changed" if rows[0][3] != marks["tree"] else "the environment changed"
            reason += f" since its latest run ({_duration(time.time() - rows[0][0])} ago, status {rows[0][1]})"
        elif rows is not None:
            reason = "this command has no recorded result"
        return {"ok": True, "valid": False, "message": f"no valid result: {reason}"}
    at, status, seconds = same[:3]
    when = f"{_duration(time.time() - at)} ago, in {_duration(seconds)}"
    message = f"passed on this exact state {when}" if status == 0 else f"no valid result: failed on this state {when}"
    return {"ok": True, "valid": status == 0, "status": status, "at": at, "seconds": round(seconds, 1), "message": message}


def _seconds(text):
    value = float(text)
    if not (math.isfinite(value) and value >= 0):
        raise ValueError(text)
    return value


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py heavy", usage="%(prog)s run [options] -- <command...>"
                                     " | last -- <command...>")
    actions = parser.add_subparsers(dest="action", required=True)
    runner = actions.add_parser("run", help="run a command, one at a time on this machine")
    runner.add_argument("--name", help="shown to the sessions that wait (default: the program)")
    runner.add_argument("--wait", type=_seconds, default=WAIT_SEC, help="seconds to wait for the lock (default 600)")
    runner.add_argument("--low-priority", action="store_true", help="lower the priority of the command")
    actions.add_parser("last", help="is there a passing result for the current state?")
    split = argv.index("--") if "--" in argv else len(argv)
    options, command = parser.parse_args(argv[:split]), argv[split + 1:]
    if not command:
        parser.error("the command goes after `--`")
    if options.action == "last":
        return last(command)
    return {"exit_code": run(command, options.name, options.wait, options.low_priority)}
