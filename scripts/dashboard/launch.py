#!/usr/bin/env python3
"""One-call launcher for the crew dashboard.

Creates the isolated venv if missing, installs requirements, spawns
server.py detached, reads the port from its first output line and prints the
URL. cwd = root of the current project (the server reads/writes ./crew/).

Usage: python launch.py [--venv DIR] [--timeout SECONDS]
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# format printed by server.py (`Crew Dashboard: http://127.0.0.1:<port>`)
URL_RE = re.compile(r"http://127\.0\.0\.1:\d+")


def venv_python(venv: Path) -> Path:
    """Interpreter inside a venv (POSIX bin/ or Windows Scripts/)."""
    posix = venv / "bin" / "python"
    return posix if posix.exists() else venv / "Scripts" / "python.exe"


def default_venv() -> Path:
    root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    base = Path(root) if root else HERE.parent.parent
    return base / ".dashboard-venv"


def parse_url(text: str):
    """First dashboard URL found in the server output, else None."""
    m = URL_RE.search(text)
    return m.group(0) if m else None


def ensure_venv(venv: Path) -> Path:
    if not venv_python(venv).exists():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    vpy = venv_python(venv)
    subprocess.run(
        [str(vpy), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r", str(HERE / "requirements.txt")],
        check=True,
    )
    return vpy


def spawn_detached(vpy: Path, log: Path) -> subprocess.Popen:
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True
    with open(log, "wb") as out:  # child keeps its own duplicated handle
        return subprocess.Popen(
            [str(vpy), "-u", str(HERE / "server.py")],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            **kwargs,
        )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--venv", type=Path, default=None)
    ap.add_argument("--timeout", type=float, default=30.0)
    args = ap.parse_args(argv)
    # fresh empty log per launch: no truncation of a running server's log, no stale URL
    fd, name = tempfile.mkstemp(prefix="crew-dashboard-", suffix=".log")
    os.close(fd)
    log = Path(name)
    try:
        vpy = ensure_venv(args.venv or default_venv())
        proc = spawn_detached(vpy, log)
    except (subprocess.CalledProcessError, OSError) as e:
        print(f"crew-dashboard: venv/install/spawn failed: {e}", file=sys.stderr)
        return 1
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        url = parse_url(log.read_text(errors="replace")[:4096])
        if url:
            print(url)
            return 0
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    if proc.poll() is None:
        proc.terminate()  # hung server: do not leave a detached orphan
    print(
        f"crew-dashboard: server did not report a URL (log: {log})\n"
        + log.read_text(errors="replace")[-500:],
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
