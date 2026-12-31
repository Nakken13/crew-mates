# -*- coding: utf-8 -*-
"""Settings of the optional features (docs/v2/V2_TARGET_ARCHITECTURE.md, D13).

`key : value` lines of `crew/CLAUDE_CONTEXT/CREW_CONFIG.md`, the file and syntax of the remote
claims settings. Precedence: line in the task file, project file, default. `/crew-update` never
rewrites that file, so a missing key is normal and means the default. Read-only, never raises
for what a file contains: a line with an unknown value counts as absent and gives a warning (shown by
`doctor`; none for the `NOT_KEPT` keys). Exception: `telemetry`, a privacy setting, is off as soon as
one line of the project file says so or has a typo, in this checkout or the main one, or if that file
cannot be read.

    config.get("telemetry")                    # "on"
    config.get("review_floor", "my-task.md")   # the task's own line first
"""
import re

import crewlib

# Accepted values, the default first.
SETTINGS = {
    "review_floor": ("quick", "standard", "deep"),
    "output_digest": ("auto", "off"),
    "context_manifest": ("auto", "off"),
    "telemetry": ("on", "off"),
}
# Features measured, then not kept (docs/v2/context-recall.md, docs/v2/spikes/output-digest-decision.md): nothing
# reads these settings. Lines left in older projects are accepted without a warning, whatever their value.
NOT_KEPT = ("context_manifest", "output_digest")
SYNONYMS = {**dict.fromkeys(("true", "1", "yes", "oui"), "on"), **dict.fromkeys(("false", "0", "no", "non"), "off")}
TASK_FOLDERS = ("CURRENT_TASKS", "TODO", "PAUSED")
PROJECT_FILE = "CLAUDE_CONTEXT/CREW_CONFIG.md"

_LINE_RE = re.compile(r"\s*([A-Za-z_][\w-]*)\s*[:=]\s*(.*?)\s*")  # line syntax of `_claims_config` (crew_hook.py)


def _pairs(path):
    """(key, value) of each `key : value` line of a file."""
    lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    return [(match[1], match[2]) for match in map(_LINE_RE.fullmatch, lines) if match]


def read_lines(path):
    """{key: value} of the `key : value` lines of a file, the first one when a key is repeated."""
    return dict(reversed(_pairs(path)))


def _all(*names):
    """These files of crew/ that exist. The main checkout is searched too: a worktree does not have
    the files that Git ignores or that are not committed yet."""
    roots = dict.fromkeys((crewlib.project_root(), crewlib.main_root()))
    paths = [root / "crew" / name for root in roots for name in names]
    return [p for p in paths if p.exists()]


def _find(*names):
    return next(iter(_all(*names)), None)


def _value(written):
    """The value of a line without its comment, synonyms replaced."""
    written = written.split("#")[0].strip().lower()
    return SYNONYMS.get(written, written)


def _telemetry_refused():
    """One line is enough, repeated or in the other checkout, and so is a file that cannot be read."""
    try:
        return any(key == "telemetry" and _value(written) not in ("", "on")
                   for path in _all(PROJECT_FILE) for key, written in _pairs(path))
    except OSError:
        return True


def resolve(task=None):
    """({key: {value, origin}}, warnings): the settings in effect, for a task if given.
    `origin`: `task`, `project` or `default`."""
    settings = {key: {"value": accepted[0], "origin": "default"} for key, accepted in SETTINGS.items()}
    warnings, sources = [], [("project", _find(PROJECT_FILE))]
    if task:
        name = f"{task.removesuffix('.md')}.md"
        path = _find(*(f"{folder}/{name}" for folder in TASK_FOLDERS))
        sources.append(("task", path))
        if path is None:
            warnings.append(f"task not found: {name}")
    for origin, path in sources:
        if path is None:
            continue
        try:
            lines = read_lines(path)
        except OSError as exc:
            warnings.append(f"{path.name} cannot be read, ignored: {exc}")
            continue
        for key, accepted in SETTINGS.items():
            written = lines.get(key, "").split("#")[0].strip()
            value = _value(written)
            if not value or key in NOT_KEPT:
                continue
            if value not in accepted:
                result = "taken as off" if key == "telemetry" else "ignored"
                warnings.append(f"{path.name}: `{key} : {written}` {result}, accepted values: {', '.join(accepted)}")
                if key != "telemetry":
                    continue
                value = "off"
            settings[key] = {"value": value, "origin": origin}
    if settings["telemetry"]["origin"] != "task" and _telemetry_refused():
        settings["telemetry"] = {"value": "off", "origin": "project"}
    return settings, warnings


def get(key, task=None):
    """Value in effect. An unknown key raises KeyError."""
    return resolve(task)[0][key]["value"]
