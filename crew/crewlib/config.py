# -*- coding: utf-8 -*-
"""Settings of the optional features (docs/v2/V2_TARGET_ARCHITECTURE.md, D13).

`key : value` lines of `crew/CLAUDE_CONTEXT/CREW_CONFIG.md`, the file and syntax of the remote
claims settings. Precedence: line in the task file, project file, default. `/crew-update` never
rewrites that file, so a missing key is normal and means the default. Read-only, never raises
for what a file contains: a line with an unknown value counts as absent and gives a warning (shown by
`doctor`). Exception: such a line turns `telemetry` off, a privacy setting is not ignored because of a typo.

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
SYNONYMS = {**dict.fromkeys(("true", "1", "yes", "oui"), "on"), **dict.fromkeys(("false", "0", "no", "non"), "off")}
TASK_FOLDERS = ("CURRENT_TASKS", "TODO", "PAUSED")

_LINE_RE = re.compile(r"\s*([A-Za-z_][\w-]*)\s*[:=]\s*(.*?)\s*")  # line syntax of `_claims_config` (crew_hook.py)


def read_lines(path):
    """{key: value} of the `key : value` lines of a file, the first one when a key is repeated."""
    found = {}
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        match = _LINE_RE.fullmatch(line)
        if match:
            found.setdefault(match[1], match[2])
    return found


def _find(*names):
    """First of these files of crew/ that exists, None if none does. The main checkout is searched
    too: a worktree does not have the files that Git ignores or that are not committed yet."""
    paths = [root / "crew" / name for root in (crewlib.project_root(), crewlib.main_root()) for name in names]
    return next((p for p in paths if p.exists()), None)


def resolve(task=None):
    """({key: {value, origin}}, warnings): the settings in effect, for a task if given.
    `origin`: `task`, `project` or `default`."""
    settings = {key: {"value": accepted[0], "origin": "default"} for key, accepted in SETTINGS.items()}
    warnings, sources = [], [("project", _find("CLAUDE_CONTEXT/CREW_CONFIG.md"))]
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
            value = SYNONYMS.get(written.lower(), written.lower())
            if not value:
                continue
            if value not in accepted:
                result = "taken as off" if key == "telemetry" else "ignored"
                warnings.append(f"{path.name}: `{key} : {written}` {result}, accepted values: {', '.join(accepted)}")
                if key != "telemetry":
                    continue
                value = "off"
            settings[key] = {"value": value, "origin": origin}
    return settings, warnings


def get(key, task=None):
    """Value in effect. An unknown key raises KeyError."""
    return resolve(task)[0][key]["value"]
