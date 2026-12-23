# -*- coding: utf-8 -*-
"""CLI of the crewlib modules: `python crew_tools.py <command> [args]`.

`<command>` is a module of `crewlib/` next to this file; its `cli(argv) -> dict` is
called and the dict printed as UTF-8 JSON. Exit code 1 when the dict has `ok: false`,
otherwise 0. A dict with an `exit_code` comes from a command that ran a program: that status
is returned and nothing printed. Any failure is JSON too, and what a module prints goes to stderr (a child
process must still pin its own stdout). Adding a module adds a command, nothing to register.
"""
import contextlib
import importlib
import json
import pathlib
import re
import sys

PACKAGE = pathlib.Path(__file__).resolve().parent / "crewlib"
NAME_RE = re.compile(r"[a-z][a-z_]*")
CLI_RE = re.compile(r"^def cli\(", re.MULTILINE)


def commands():
    """Modules of the package that define `cli()` (read as text: a broken one stays listed)."""
    return sorted(p.stem for p in PACKAGE.glob("*.py")
                  if NAME_RE.fullmatch(p.stem) and CLI_RE.search(p.read_text(encoding="utf-8", errors="replace")))


def _failure(message):
    """(exit code, JSON text) of a failure, with the available commands."""
    return 1, json.dumps({"ok": False, "error": message, "commands": commands()}, ensure_ascii=False)


def run(argv):
    """(exit code, JSON text or None) for a command line. Never raises."""
    name = argv[0] if argv else ""
    if name not in commands():
        return _failure(f"unknown command: {name!r}" if name else "usage: crew_tools.py <command> [args]")
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = importlib.import_module(f"crewlib.{name}").cli(argv[1:])
        if not isinstance(result, dict):
            raise TypeError(f"cli() returned {type(result).__name__}, expected dict")
        if "exit_code" in result:
            return result["exit_code"], None
        return (1 if result.get("ok") is False else 0), json.dumps(result, ensure_ascii=False, allow_nan=False)
    except (Exception, SystemExit) as exc:  # SystemExit: argparse, its text is on stderr
        if isinstance(exc, SystemExit) and not exc.code:  # --help
            return 0, json.dumps({"ok": True})
        return _failure(f"{name}: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    code, text = run(sys.argv[1:])
    # backslashreplace: a lone surrogate (odd file name) becomes `\udcXX`, a valid JSON escape
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    if text is not None:
        print(text)
    sys.exit(code)
