# -*- coding: utf-8 -*-
"""Tests for crewlib/config.py (settings) and crewlib/doctor.py (diagnosis), in paths with a
space and an accent. The doctor runs as a real process on a copy of the engine."""
import contextlib
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
import crewlib  # noqa: E402
from crewlib import config, doctor  # noqa: E402
from test_crewlib_store import _git  # noqa: E402

DEFAULTS = {"review_floor": "quick", "output_digest": "auto", "context_manifest": "auto", "telemetry": "on"}


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _config(root, text):
    return _write(root / "crew" / "CLAUDE_CONTEXT" / "CREW_CONFIG.md", text)


def _task(root, text, folder="CURRENT_TASKS"):
    return _write(root / "crew" / folder / "t.md", text)


# --- config -----------------------------------------------------------------

@pytest.fixture
def project(tmp_path, monkeypatch):
    """Project without CREW_CONFIG.md, whose main checkout is another folder."""
    root, main = tmp_path / "mon projét", tmp_path / "principal"
    for folder in (root, main):
        (folder / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    monkeypatch.setattr(crewlib, "project_root", lambda: root)
    monkeypatch.setattr(crewlib, "main_root", lambda: main)
    return root


def _origins(task=None):
    settings, _ = config.resolve(task)
    return {key: setting["origin"] for key, setting in settings.items()}


def test_without_a_file_every_key_has_its_default(project):
    assert {key: config.get(key) for key in DEFAULTS} == DEFAULTS
    assert _origins() == dict.fromkeys(DEFAULTS, "default")
    assert config.resolve()[1] == []


def test_an_older_file_without_the_new_keys_means_the_defaults(project):
    _config(project, "remote_claims : true\n")
    assert {key: config.get(key) for key in DEFAULTS} == DEFAULTS
    assert config.resolve()[1] == []


@pytest.mark.parametrize("text", [
    "review_floor : deep\n", "review_floor: deep\n", "  review_floor = deep  \n", "review_floor : Deep\n",
    "# Titre\r\n\r\nreview_floor : deep\r\n", "\ufeffreview_floor : deep\n", "review_floor\u00a0: deep\n",
])
def test_accepted_spellings_of_a_line(project, text):
    _config(project, text)
    assert config.get("review_floor") == "deep"
    assert _origins()["review_floor"] == "project"


def test_a_commented_line_is_ignored(project):
    _config(project, "# review_floor : deep\n")
    assert config.get("review_floor") == "quick"


def test_the_first_of_repeated_lines_wins(project):
    _config(project, "review_floor : deep\nreview_floor : standard\n")
    assert config.get("review_floor") == "deep"


def test_an_unknown_value_is_the_default_and_one_warning(project):
    _config(project, "review_floor : none\n")
    assert config.get("review_floor") == "quick"
    settings, warnings = config.resolve()
    assert settings["review_floor"] == {"value": "quick", "origin": "default"}
    assert len(warnings) == 1
    assert "review_floor" in warnings[0] and "none" in warnings[0] and "quick, standard, deep" in warnings[0]


@pytest.mark.parametrize("written, value, warned", [
    ("", "on", False), ("ON", "on", False), ("yes", "on", False), ("oui", "on", False), ("off # why", "off", False),
    ("false", "off", False), ("non", "off", False), ("of", "off", True), ("maybe", "off", True),
])
def test_a_typo_never_turns_telemetry_on(project, written, value, warned):
    """Same reading as the collector (telemetry.py): a privacy setting is not ignored because of a typo."""
    _config(project, f"telemetry : {written}\n")
    assert config.get("telemetry") == value
    warnings = config.resolve()[1]
    assert len(warnings) == warned and all("taken as off" in w for w in warnings)


def test_a_file_that_is_not_utf8_is_still_read(project):
    path = _config(project, "")
    path.write_bytes("# réglages\nreview_floor : deep\n".encode("latin-1"))
    assert config.get("review_floor") == "deep"


def test_an_unreadable_file_means_the_defaults_without_telemetry_and_one_warning(project):
    """It may say `telemetry : off`: nobody can tell."""
    (project / "crew" / "CLAUDE_CONTEXT" / "CREW_CONFIG.md").mkdir()
    settings, warnings = config.resolve()
    assert settings.pop("telemetry") == {"value": "off", "origin": "project"}
    assert {s["origin"] for s in settings.values()} == {"default"}
    assert len(warnings) == 1 and "CREW_CONFIG.md" in warnings[0]


def test_a_worktree_without_the_file_uses_the_main_checkout_one(project):
    """CREW_CONFIG.md may be ignored by Git or not committed yet: `telemetry : off` must hold there too."""
    _config(crewlib.main_root(), "telemetry : off\n")
    assert config.get("telemetry") == "off"
    assert _origins()["telemetry"] == "project"
    _config(project, "review_floor : deep\ntelemetry : on\n")  # its own file, once there, is the only one read
    _config(crewlib.main_root(), "review_floor : standard\ntelemetry : off\n")
    assert config.get("review_floor") == "deep"
    assert config.get("telemetry") == "off"  # except for this one: off anywhere means off


@pytest.mark.parametrize("text", ["telemetry : on\ntelemetry : off\n", "telemetry : off\ntelemetry : on\n"])
def test_one_line_is_enough_to_turn_telemetry_off(project, text):
    _config(project, text)
    assert config.get("telemetry") == "off"


def test_a_task_line_wins_over_the_project_file(project):
    _config(project, "review_floor : deep\ntelemetry : off\n")
    _task(project, "# T\nreview_floor : standard\n")
    assert config.get("review_floor", "t.md") == config.get("review_floor", "t") == "standard"
    assert config.get("review_floor") == "deep"
    assert _origins("t")["review_floor"] == "task"
    assert _origins("t")["telemetry"] == "project"


def test_an_unknown_task_value_leaves_the_project_one(project):
    _config(project, "review_floor : deep\n")
    _task(project, "review_floor : none\n")
    settings, warnings = config.resolve("t")
    assert settings["review_floor"] == {"value": "deep", "origin": "project"}
    assert len(warnings) == 1 and "t.md" in warnings[0]


@pytest.mark.parametrize("folder", ["TODO", "CURRENT_TASKS", "PAUSED"])
def test_a_task_that_only_exists_in_the_main_checkout_is_found(project, folder):
    """crew/ may be ignored by Git: a worktree then has no task file."""
    _task(crewlib.main_root(), "review_floor : deep\n", folder)
    assert config.get("review_floor", "t") == "deep"


def test_a_missing_task_is_a_warning(project):
    settings, warnings = config.resolve("nope")
    assert settings["review_floor"]["origin"] == "default"
    assert len(warnings) == 1 and "nope.md" in warnings[0]


def test_an_unknown_key_is_a_bug_of_the_caller(project):
    with pytest.raises(KeyError):
        config.get("reviewfloor")


def test_the_template_documents_every_key_that_has_an_effect_with_its_default():
    template = CREW.parent / "template" / "crew" / "CLAUDE_CONTEXT" / "CREW_CONFIG.md"
    lines = config.read_lines(template)
    assert {key: lines.get(key) for key in DEFAULTS} == {**DEFAULTS, **dict.fromkeys(config.NOT_KEPT)}


# --- doctor -----------------------------------------------------------------

def _copy_engine(folder):
    for name in ("crew_tools.py", "crew_hook.py", "crew_update.py"):
        shutil.copyfile(CREW / name, folder / name)
    shutil.copytree(CREW / "crewlib", folder / "crewlib", ignore=shutil.ignore_patterns("__pycache__"))


@pytest.fixture
def clone(tmp_path):
    """<tmp>/mon projét: a manual clone under Git, engine included."""
    root = tmp_path / "mon projét"
    (root / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    _copy_engine(root / "crew")
    _git(root, "init", "-q", "-b", "main")
    return root


def _doctor(root, *args, engine=None, **env):
    """JSON of the doctor, which must exit 0. The home folder is an empty one: no user settings.
    A variable given as None is removed."""
    home = root.parent / "home"
    home.mkdir(exist_ok=True)
    base = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PROJECT_DIR", "CLAUDE_PLUGIN_ROOT")}
    env = {**base, "HOME": str(home), "USERPROFILE": str(home), "PYTHONDONTWRITEBYTECODE": "1",
           "CLAUDE_PROJECT_DIR": str(root), **env}
    p = subprocess.run([sys.executable, str((engine or root / "crew") / "crew_tools.py"), *(args or ("doctor",))], cwd=root,
                       env={k: v for k, v in env.items() if v is not None},
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    assert p.returncode == 0, (p.stdout + p.stderr).decode("utf-8", "replace")
    return json.loads(p.stdout.decode("utf-8"))


def _tree(root):
    """{path: (content, mtime)} of everything under `root`, .git included."""
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns)
            for p in root.rglob("*")}


def _damaged_store(root):
    return _write(root / "crew" / ".local" / "crew.db", "not a database " * 100)


def test_doctor_of_a_healthy_manual_clone(clone):
    _config(clone, "telemetry : off\n")
    _write(clone / "crew" / "CLAUDE_CONTEXT" / "SCAFFOLD_VERSION.json", '{"version": "1.2.3", "files": {}}')
    out = _doctor(clone)
    assert out["ok"] is True and out["problems"] == []
    assert out["store"]["state"] == "missing" and not (clone / "crew" / ".local").exists()
    assert out["engine"]["version"] == out["project"]["version"] == "1.2.3"
    assert out["plugin"] is None
    assert out["python"] == ".".join(map(str, sys.version_info[:3]))
    assert out["git"].startswith("2.")
    assert out["settings"]["review_floor"] == {"value": "quick", "origin": "default"}
    assert out["settings"]["telemetry"] == {"value": "off", "origin": "project"}
    assert out["features"] == {
        "review floor": "active", "usage figures": "off", "remote claims": "off",
        "context manifest": "not in use (measured, not kept)", "output digest": "not in use (measured, not kept)"}
    for text in ("review_floor", "quick (default)", "off (project)", "FTS5", "No problem found"):
        assert text in out["report"]


def test_doctor_shows_the_settings_of_a_task(clone):
    _task(clone, "review_floor : deep\n")
    assert _doctor(clone, "doctor", "--task", "t")["settings"]["review_floor"] == {"value": "deep", "origin": "task"}


def test_an_unknown_value_is_one_problem_in_the_report(clone):
    _config(clone, "review_floor : none\n")
    out = _doctor(clone)
    assert out["settings"]["review_floor"]["value"] == "quick"
    assert len(out["problems"]) == 1
    assert out["problems"][0] in out["report"]


def test_a_feature_that_was_not_kept_is_not_in_use_whatever_its_setting(clone):
    """Even if the files that would provide them exist: `context.py` does, it is still a command."""
    _write(clone / "hooks" / "mods" / "output-digest.ts", "")
    _config(clone, "telemetry : off\noutput_digest : off\ncontext_manifest : on\n")  # an accepted value, an unknown one
    out = _doctor(clone)
    assert (clone / "crew" / "crewlib" / "context.py").is_file()
    assert out["features"]["context manifest"] == out["features"]["output digest"] == "not in use (measured, not kept)"
    assert out["report"].count("not in use (measured, not kept)") == 2
    assert set(out["settings"]) == {"review_floor", "telemetry"}
    assert out["problems"] == []


def test_a_corrupt_store_is_left_as_is_and_named_with_a_command_that_repairs_it(clone):
    _damaged_store(clone)
    before = _tree(clone)
    out = _doctor(clone)
    assert _tree(clone) == before  # `__pycache__` aside (off in `_doctor`): any command of the engine creates it
    assert out["store"]["state"] == "corrupt"
    assert len(out["problems"]) == 1
    assert "corrupt" in out["problems"][0] and "crew_tools.py\" store prune" in out["problems"][0]
    _doctor(clone, "store", "prune")
    out = _doctor(clone)
    assert out["store"]["state"] == "ok" and out["problems"] == []


def test_damage_that_prune_does_not_meet_has_a_command_too(clone):
    path = clone / "crew" / ".local" / "crew.db"
    path.parent.mkdir()
    with contextlib.closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE figures(x)")
        page = db.execute("SELECT rootpage FROM sqlite_master").fetchone()[0]
        size = db.execute("PRAGMA page_size").fetchone()[0]
        db.commit()
    with path.open("r+b") as f:
        f.seek((page - 1) * size)
        f.write(b"\xff" * size)
    _doctor(clone, "store", "prune")
    out = _doctor(clone)
    assert out["store"]["state"] == "corrupt"
    assert "store purge --yes" in out["problems"][0] and "deletes" in out["problems"][0]
    _doctor(clone, "store", "purge", "--yes")
    assert _doctor(clone)["problems"] == []


def test_doctor_answers_without_git(clone, tmp_path):
    empty = tmp_path / "vide"
    empty.mkdir()
    out = _doctor(clone, PATH=str(empty))
    assert out["git"] is None
    assert any("Git" in p for p in out["problems"])


def test_doctor_answers_outside_a_checkout(clone):
    shutil.rmtree(clone / ".git", onerror=lambda f, p, _: (os.chmod(p, 0o700), f(p)))
    out = _doctor(clone, GIT_CEILING_DIRECTORIES=str(clone.parent))
    assert any("Git checkout" in p for p in out["problems"])


def test_local_hooks_next_to_the_plugin_are_reported(clone):
    command = 'python "$CLAUDE_PROJECT_DIR/crew/crew_hook.py" gate'
    _write(clone / ".claude" / "settings.json", json.dumps({
        "enabledPlugins": {"crew-mates@crew-mates": True},
        "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}))
    out = _doctor(clone)
    assert any("PreToolUse" in d for d in out["duplicates"])
    assert any("/crew-update" in p for p in out["problems"])


@pytest.fixture
def plugin(clone, tmp_path):
    """Root of a plugin that holds the engine."""
    root = tmp_path / "plugin"
    shutil.copytree(clone / "crew", root / "scripts")
    _write(root / ".claude-plugin" / "plugin.json", json.dumps({"name": "crew-mates", "version": "9.8.7"}))
    return root


def test_from_a_terminal_the_plugin_engine_checks_the_current_folder(clone, plugin):
    """Claude Code does not set CLAUDE_PROJECT_DIR there."""
    _config(clone, "telemetry : off\n")
    _damaged_store(clone)
    out = _doctor(clone, engine=plugin / "scripts", CLAUDE_PROJECT_DIR=None)
    assert out["project"]["path"] == str(clone)
    assert out["settings"]["telemetry"]["value"] == "off"
    assert out["store"]["state"] == "corrupt"
    assert f"From {clone}, run: " in out["problems"][0]  # else `store prune` repairs another folder
    assert _doctor(clone, "store", "prune", engine=plugin / "scripts", CLAUDE_PROJECT_DIR=None)["replaced"]


def test_a_folder_without_crew_is_a_problem(plugin, tmp_path):
    other = tmp_path / "autre"
    other.mkdir()
    out = _doctor(other, engine=plugin / "scripts", CLAUDE_PROJECT_DIR=None)
    assert any("not a crew project" in p for p in out["problems"])


def test_a_worktree_of_a_project_whose_crew_folder_is_ignored_by_git_is_healthy(clone, tmp_path):
    _config(clone, "telemetry : off\n")
    _write(clone / ".gitignore", "crew/\n")
    worktree = tmp_path / "lot é"
    for args in (["add", ".gitignore"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "c"],
                 ["worktree", "add", "-q", "-b", "side", str(worktree)]):
        _git(clone, *args)
    out = _doctor(worktree, engine=clone / "crew")
    assert not (worktree / "crew").exists()
    assert out["settings"]["telemetry"] == {"value": "off", "origin": "project"}
    assert out["problems"] == []


def test_local_copies_served_by_the_plugin_are_reported(clone, plugin):
    """The engine runs from the plugin; the project still has a skill it serves."""
    _write(plugin / "skills" / "crew-status" / "SKILL.md", "x")
    _write(clone / ".claude" / "skills" / "crew-status" / "SKILL.md", "x")
    _write(clone / ".claude" / "settings.json", json.dumps({"enabledPlugins": {"crew-mates@crew-mates": True}}))
    out = _doctor(clone, engine=plugin / "scripts")
    assert out["engine"]["version"] == out["plugin"] == "9.8.7"
    assert ".claude/skills/crew-status/" in out["duplicates"]


def test_doctor_answers_when_a_part_is_missing(clone):
    """A manual clone does not receive crew_update.py."""
    (clone / "crew" / "crew_update.py").unlink()
    out = _doctor(clone)
    assert out["duplicates"] is None
    assert out["settings"]["review_floor"]["value"] == "quick"


# --- features ---------------------------------------------------------------

def _features(tmp_path, present=(), store_state="ok", **values):
    for rel in present:
        _write(tmp_path / rel, "")
    settings = {key: {"value": values.get(key, default), "origin": "default"} for key, default in DEFAULTS.items()}
    return doctor.features(settings, {"state": store_state, "reason": "disk on fire"}, tmp_path / "scripts", False)


def test_a_feature_that_is_not_shipped_is_unavailable(tmp_path):
    assert _features(tmp_path)["usage figures"].startswith("unavailable (")


def test_a_shipped_feature_is_active_unless_turned_off(tmp_path):
    files = ["scripts/crewlib/risk.py", "scripts/crewlib/telemetry.py"]
    found = _features(tmp_path, files)
    assert found["review floor"] == found["usage figures"] == "active"
    assert _features(tmp_path, files, telemetry="off")["usage figures"] == "off"


@pytest.mark.parametrize("state", ["corrupt", "newer", "unavailable"])
def test_a_feature_that_needs_a_broken_store_is_unavailable(tmp_path, state):
    found = _features(tmp_path, ["scripts/crewlib/risk.py", "scripts/crewlib/telemetry.py"], state)
    assert found["usage figures"].startswith("unavailable (") and state in found["usage figures"]
    assert found["review floor"] == "active"
