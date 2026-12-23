# -*- coding: utf-8 -*-
"""What is installed, what is set, and why an optional feature is inactive.

Command: `doctor [--task <slug>]`. Writes nothing (Python's own `__pycache__` aside) and always
answers: a part that fails becomes a line of `problems`, the others are still shown. `report` is
the same content as text.
"""
import argparse
import contextlib
import json
import os
import pathlib
import sqlite3
import sys

import crewlib
from crewlib import config, gitstate

ENGINE = pathlib.Path(__file__).resolve().parent.parent  # crew/ (local copy) or scripts/ (plugin)
MIN_PYTHON = (3, 11)

# Optional features: name, setting, file that provides it (from the parent of ENGINE, `{engine}` being
# its name), needs the local store. A file not shipped yet gives "unavailable". "active" means shipped
# and turned on: a feature that can stop by itself at run time brings its own check here.
FEATURES = (
    ("review floor", "review_floor", "{engine}/crewlib/risk.py", False),
    ("usage figures", "telemetry", "{engine}/crewlib/telemetry.py", True),
    ("context manifest", "context_manifest", "{engine}/crewlib/context.py", True),
    ("output digest", "output_digest", "hooks/mods/output-digest.ts", False),
)


def _version(path, name=None):
    """`version` of a JSON file, None if it is unusable or if its `name` is not the expected one."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        data = json.loads(path.read_text(encoding="utf-8"))
        if name in (None, data.get("name")):
            return data.get("version")
    return None


def _plugin_version(root):
    """Version of the crew-mates plugin whose root is `root`, None if it is not one."""
    return _version(pathlib.Path(root) / ".claude-plugin" / "plugin.json", "crew-mates")


def _git_version(root):
    out = gitstate._out(root, "--version")
    return out.decode("utf-8", "replace").strip().removeprefix("git version ") if out else None


def _has_fts5():
    with contextlib.closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        except sqlite3.Error:
            return False
    return True


def _store_info():
    try:
        from crewlib import store  # here: its import fails on a Python that is too old
        return store.info()
    except Exception as exc:
        return {"state": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}


def _store_problem(info, root):
    state, reason = info["state"], info.get("reason")
    if state == "corrupt":  # prune only replaces the database if its own queries meet the damage
        return (f"local store corrupt ({reason}). With CLAUDE_PROJECT_DIR set to {root}, run: "
                f"python \"{ENGINE / 'crew_tools.py'}\" store prune (sets it aside and starts an empty one). "
                "Still corrupt after that: store purge --yes (deletes crew/.local: usage history, checkpoints, logs)")
    return None if state in ("ok", "missing") else f"local store {state}: {reason}"


def _duplicates(root):
    """What the project loads a second time next to the plugin: local hooks, copied skills and personas.
    None when it cannot be checked."""
    try:
        import crew_update  # not shipped to every manual clone
    except ImportError:
        return None
    found = [f"{event} hook" for event in crew_update.detect_double_hook(root)]
    if crew_update.detect_mode(root, source_root=ENGINE.parent) == "migrate":
        copies = [unit["path"] for unit in crew_update.local_copy_units(root, ENGINE.parent)]
        found += copies or ["crew skills copied in .claude/skills/"]  # engine run from the project: no list
    return found


def features(settings, store_info, engine=ENGINE, claims=False):
    """{name: "active", "off" or "unavailable (reason)"}."""
    found = {}
    for name, key, provider, needs_store in FEATURES:
        path = engine.parent / provider.format(engine=engine.name)
        if settings[key]["value"] == "off":
            found[name] = "off"
        elif not path.is_file():
            found[name] = f"unavailable (not in this installation: no {path.name})"
        elif needs_store and store_info["state"] not in ("ok", "missing"):
            found[name] = f"unavailable (local store {store_info['state']})"
        else:
            found[name] = "active"
    found["remote claims"] = "active" if claims else "off"
    return found


def diagnose(task=None):
    root = pathlib.Path(crewlib.project_root())
    problems = []

    def attempt(what, action, fallback=None):
        try:
            return action()
        except Exception as exc:
            problems.append(f"{what} could not be checked: {type(exc).__name__}: {exc}")
            return fallback

    # The main checkout too: a worktree has no crew/ when Git ignores it.
    if not any((pathlib.Path(r) / "crew" / "CLAUDE_CONTEXT").is_dir() for r in (root, crewlib.main_root())):
        problems.append(f"not a crew project: {root}. Run this command from the project folder")
    settings, warnings = config.resolve(task)
    problems += warnings
    plugin_env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    running = _plugin_version(ENGINE.parent)
    files = _version(root / "crew" / "CLAUDE_CONTEXT" / "SCAFFOLD_VERSION.json")  # written by /crew-update
    out = {
        "ok": True,
        "engine": {"version": running or files, "path": str(ENGINE)},
        "plugin": running or (_plugin_version(plugin_env) if plugin_env else None),
        "project": {"version": files, "path": str(root)},
        "python": ".".join(map(str, sys.version_info[:3])),
        "git": _git_version(root),
        "fts5": attempt("FTS5", _has_fts5, False),
        "store": _store_info(),
        "duplicates": attempt("double loading", lambda: _duplicates(root)),
        "settings": settings,
    }
    out["features"] = features(settings, out["store"], claims=attempt("remote claims", lambda: crewlib._hook().claims_enabled(), False))
    if sys.version_info < MIN_PYTHON:
        problems.append(f"Python {out['python']} is too old: {'.'.join(map(str, MIN_PYTHON))} or later is needed")
    if out["git"] is None:
        problems.append("Git not found: install it or add it to PATH")
    else:
        checkout = gitstate.snapshot(root)
        if not checkout["ok"]:
            problems.append(checkout["reason"])
    if problem := _store_problem(out["store"], root):
        problems.append(problem)
    if out["duplicates"]:
        problems.append("crew parts loaded twice, by the plugin and by the project: /crew-update offers to remove the local ones")
    out["problems"] = problems
    out["report"] = render(out)
    return out


def render(out):
    """Text of a diagnosis."""
    def version(value):
        return value or "unknown version"

    twice = out["duplicates"]
    rows = [
        ("Engine", f"{version(out['engine']['version'])} - {out['engine']['path']}"),
        ("Plugin", out["plugin"] or "this engine does not run from the plugin"),
        ("Project files", f"{version(out['project']['version'])} - {out['project']['path']}"),
        ("Python", out["python"]),
        ("Git", out["git"] or "not found"),
        ("FTS5", "available" if out["fts5"] else "not available"),
        ("Local store", "not created yet" if out["store"]["state"] == "missing" else out["store"]["state"]),
        ("Loaded twice", "not checked" if twice is None else ", ".join(twice) or "nothing"),
    ]
    sections = [
        ("Installation", rows),
        ("Settings", [(key, f"{s['value']} ({s['origin']})") for key, s in out["settings"].items()]),
        ("Optional features", list(out["features"].items())),
    ]
    lines = []
    for title, content in sections:
        width = max(len(name) for name, _ in content)
        lines += [title, *(f"  {name:<{width}}  {value}" for name, value in content), ""]
    problems = out["problems"]
    lines += ["Problems", *(f"  - {p}" for p in problems)] if problems else ["No problem found"]
    return "\n".join(lines)


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py doctor")
    parser.add_argument("--task", help="show the settings in effect for this task")
    args = parser.parse_args(argv)
    if ENGINE.name != "crew" and not os.environ.get("CLAUDE_PROJECT_DIR"):
        os.environ["CLAUDE_PROJECT_DIR"] = os.getcwd()  # plugin: the project is not next to the engine (read when the hook loads)
    return diagnose(args.task)
