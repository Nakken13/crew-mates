# -*- coding: utf-8 -*-
"""Launcher for the crew skills' `!` injections (SKILL.md dynamic context).

Called at skill load, before the model sees the skill:
    python3 "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" <subcommand>

Why a file and not an inline snippet: an injected command may not contain any
shell variable (the permission check aborts the skill), `${CLAUDE_PLUGIN_ROOT}`
is only substituted in plugin skills, and neither it nor CLAUDE_PROJECT_DIR is
an env var in the injected shell. `${CLAUDE_SKILL_DIR}` works in both layouts,
so the engine is found from this file's own location — never from argv:
  - plugin:  <plugin>/skills/crew-run.py          -> <plugin>/scripts/crew_hook.py
  - project: <project>/.claude/skills/crew-run.py -> <project>/crew/crew_hook.py

The project dir is handed to the engine as CLAUDE_PROJECT_DIR untouched: root
resolution stays the engine's (`_project_root`). Only the read-only subcommands
below are accepted. Always exits 0: any failure is printed as one
`CREW_ERROR: ...` line, so the skill still loads and the model sees the error
instead of an empty placeholder. Stdlib only.
"""
import json
import os
import pathlib
import subprocess
import sys

SUBCOMMANDS = ("count", "status", "next-task", "new-task-state", "version")
HERE = pathlib.Path(__file__).resolve().parent  # <plugin>/skills or <project>/.claude/skills
PLUGIN = (HERE.parent / "scripts" / "crew_hook.py").is_file()
LAYOUT_ROOT = HERE.parent if PLUGIN else HERE.parent.parent  # plugin root / project root
ENGINE = LAYOUT_ROOT / ("scripts" if PLUGIN else "crew") / "crew_hook.py"


class CrewError(Exception):
    pass


def _run_engine(project: pathlib.Path, sub: str) -> str:
    if not ENGINE.is_file():
        raise CrewError(f"crew_hook.py not found next to the launcher ({ENGINE})")
    env = dict(os.environ, CLAUDE_PROJECT_DIR=str(project), PYTHONIOENCODING="utf-8")
    try:
        out = subprocess.run([sys.executable, str(ENGINE), sub], cwd=str(project), env=env,
                             stdin=subprocess.DEVNULL, capture_output=True,
                             encoding="utf-8", errors="replace", timeout=90)
    except subprocess.TimeoutExpired:
        raise CrewError(f"crew_hook.py {sub} timed out")
    if out.returncode != 0:
        tail = (out.stderr or out.stdout).strip().splitlines()[-3:]
        raise CrewError(f"crew_hook.py {sub} exited {out.returncode}: " + " | ".join(tail))
    if not out.stdout.strip():
        raise CrewError(f"crew_hook.py {sub} printed nothing")
    return out.stdout.rstrip("\n")


def _version() -> str:
    pj = LAYOUT_ROOT / ".claude-plugin" / "plugin.json"
    if pj.is_file():
        return "v" + json.loads(pj.read_text(encoding="utf-8"))["version"]
    return "unknown version"


def main(argv) -> str:
    if len(argv) != 2:
        raise CrewError("usage: crew-run.py <project dir> <" + "|".join(SUBCOMMANDS) + ">")
    project, sub = pathlib.Path(argv[0]), argv[1]
    if sub not in SUBCOMMANDS:
        raise CrewError(f"subcommand {sub!r} not allowed here")
    if sub == "version":
        return _version()
    if not project.is_dir():
        raise CrewError(f"project dir not found: {project}")
    return _run_engine(project, sub)


if __name__ == "__main__":
    try:
        text = main(sys.argv[1:])
    except CrewError as exc:
        text = f"CREW_ERROR: {exc}"
    except Exception as exc:  # never abort the skill: show the error instead
        text = f"CREW_ERROR: {type(exc).__name__}: {exc}"
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(text)
    sys.exit(0)
