# -*- coding: utf-8 -*-
"""Launcher for the crew skills' `!` injections (SKILL.md dynamic context).

Called at skill load, before the model sees the skill:
    python3 "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" <subcommand>

Why a file and not an inline snippet: an injected command may not contain any
shell variable (the permission check aborts the skill), `${CLAUDE_PLUGIN_ROOT}`
is only substituted in plugin skills, and none of these exist as env vars in the
injected shell. `${CLAUDE_SKILL_DIR}` works in both layouts, so this launcher
resolves the engine itself:
  - plugin:  <plugin>/skills/crew-run.py   -> <plugin>/scripts/crew_hook.py
  - project: <project>/.claude/skills/...  -> <project>/crew/crew_hook.py

Only the read-only subcommands below are accepted (the skill's `allowed-tools`
pre-approves this file for the whole turn). Always exits 0: any failure is
printed as one `CREW_ERROR: ...` line, so the skill still loads and the model
sees the error instead of an empty placeholder. Python 3.8+, stdlib only.
"""
import json
import os
import pathlib
import subprocess
import sys

ENGINE_SUBCOMMANDS = ("count", "status", "next-task")
LOCAL_SUBCOMMANDS = ("version", "new-task-state")
TASK_DIRS = ("TODO", "CURRENT_TASKS", "PAUSED")
HERE = pathlib.Path(__file__).resolve().parent


class CrewError(Exception):
    pass


def _crew_root(project: pathlib.Path) -> pathlib.Path:
    """Nearest folder holding crew/, from the project dir upwards (else the project dir)."""
    for p in (project, *project.parents):
        if (p / "crew").is_dir():
            return p
    return project


def _engine(root: pathlib.Path) -> pathlib.Path:
    for cand in (HERE.parent / "scripts" / "crew_hook.py", root / "crew" / "crew_hook.py"):
        if cand.is_file():
            return cand
    raise CrewError(f"crew_hook.py not found (plugin scripts/ or {root / 'crew'})")


def _run_engine(root: pathlib.Path, sub: str) -> str:
    env = dict(os.environ, CLAUDE_PROJECT_DIR=str(root), PYTHONIOENCODING="utf-8")
    try:
        out = subprocess.run([sys.executable, str(_engine(root)), sub], cwd=str(root), env=env,
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=90)
    except subprocess.TimeoutExpired:
        raise CrewError(f"crew_hook.py {sub} timed out")
    if out.returncode != 0:
        tail = (out.stderr or out.stdout).strip().splitlines()[-3:]
        raise CrewError(f"crew_hook.py {sub} exited {out.returncode}: " + " | ".join(tail))
    if not out.stdout.strip():
        raise CrewError(f"crew_hook.py {sub} printed nothing")
    return out.stdout.rstrip("\n")


def _version(root: pathlib.Path) -> str:
    for pj in (HERE.parent / ".claude-plugin" / "plugin.json", root / ".claude-plugin" / "plugin.json"):
        if pj.is_file():
            return "v" + json.loads(pj.read_text(encoding="utf-8"))["version"]
    return "unknown version"


def _new_task_state(root: pathlib.Path) -> str:
    lines = []
    for d in TASK_DIRS:
        folder = root / "crew" / d
        names = sorted(p.name for p in folder.glob("*.md") if p.name != "INDEX.md") if folder.is_dir() else []
        lines.append(f"{d}: " + (", ".join(names) if names else "(none)"))
    cfg = root / "crew" / "CLAUDE_CONTEXT" / "CREW_CONFIG.md"
    team = cfg.is_file() and "remote_claims : true" in cfg.read_text(encoding="utf-8", errors="replace")
    lines.append(f"remote_claims: {'true' if team else 'false'}")
    lines.append("count:")
    lines.append(_run_engine(root, "count"))
    return "\n".join(lines)


def main(argv) -> str:
    if len(argv) != 2:
        raise CrewError("usage: crew-run.py <project dir> <" + "|".join(ENGINE_SUBCOMMANDS + LOCAL_SUBCOMMANDS) + ">")
    project, sub = pathlib.Path(argv[0]), argv[1]
    if sub not in ENGINE_SUBCOMMANDS + LOCAL_SUBCOMMANDS:
        raise CrewError(f"subcommand {sub!r} not allowed here")
    if not project.is_dir():
        raise CrewError(f"project dir not found: {project}")
    root = _crew_root(project.resolve())
    if sub == "version":
        return _version(root)
    if sub == "new-task-state":
        return _new_task_state(root)
    return _run_engine(root, sub)


if __name__ == "__main__":
    try:
        text = main(sys.argv[1:])
    except CrewError as exc:
        text = f"CREW_ERROR: {exc}"
    except Exception as exc:  # never abort the skill: show the error instead
        text = f"CREW_ERROR: {type(exc).__name__}: {exc}"
    sys.stdout.reconfigure(encoding="utf-8")
    print(text)
    sys.exit(0)
