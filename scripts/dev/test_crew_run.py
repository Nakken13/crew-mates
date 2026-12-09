# -*- coding: utf-8 -*-
"""Tests for .claude/skills/crew-run.py: the launcher that SKILL.md `!` injections
call. It must find the engine in both layouts (plugin / project skills), accept
only whitelisted subcommands, and never fail silently (always exit 0, errors as a
`CREW_ERROR:` line the model sees)."""
import json
import pathlib
import shutil
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[2]
LAUNCHER = REPO / ".claude" / "skills" / "crew-run.py"

FAKE_ENGINE = (
    "import json, os, sys\n"
    "print(json.dumps({'argv': sys.argv[1:], 'project': os.environ.get('CLAUDE_PROJECT_DIR'),"
    " 'engine': os.path.abspath(__file__)}))\n"
)


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run(launcher, *args):
    out = subprocess.run([sys.executable, str(launcher), *args], capture_output=True, text=True,
                         encoding="utf-8")
    return out.returncode, out.stdout


def _project_layout(tmp_path, engine=FAKE_ENGINE):
    """Dev repo / manual clone: <project>/.claude/skills/crew-run.py + <project>/crew/crew_hook.py."""
    proj = tmp_path / "proj"
    launcher = proj / ".claude" / "skills" / "crew-run.py"
    launcher.parent.mkdir(parents=True)
    shutil.copy(LAUNCHER, launcher)
    if engine is not None:
        _write(proj / "crew" / "crew_hook.py", engine)
    for d in ("TODO", "CURRENT_TASKS", "PAUSED"):
        (proj / "crew" / d).mkdir(parents=True, exist_ok=True)
    return proj, launcher


def _plugin_layout(tmp_path, proj):
    """Plugin: <plugin>/skills/crew-run.py + <plugin>/scripts/crew_hook.py."""
    plugin = tmp_path / "plugin"
    launcher = plugin / "skills" / "crew-run.py"
    launcher.parent.mkdir(parents=True)
    shutil.copy(LAUNCHER, launcher)
    _write(plugin / "scripts" / "crew_hook.py", FAKE_ENGINE)
    _write(plugin / ".claude-plugin" / "plugin.json", json.dumps({"name": "crew-mates", "version": "9.8.7"}))
    return plugin, launcher


def test_project_layout_runs_project_engine_with_project_dir(tmp_path):
    proj, launcher = _project_layout(tmp_path)
    rc, out = _run(launcher, str(proj), "count")
    assert rc == 0
    data = json.loads(out)
    assert data["argv"] == ["count"]
    assert pathlib.Path(data["project"]) == proj
    assert pathlib.Path(data["engine"]) == proj / "crew" / "crew_hook.py"


def test_plugin_layout_prefers_plugin_engine(tmp_path):
    proj, _ = _project_layout(tmp_path)
    plugin, launcher = _plugin_layout(tmp_path, proj)
    rc, out = _run(launcher, str(proj), "next-task")
    assert rc == 0
    data = json.loads(out)
    assert data["argv"] == ["next-task"]
    assert pathlib.Path(data["engine"]) == plugin / "scripts" / "crew_hook.py"
    assert pathlib.Path(data["project"]) == proj


def test_status_is_allowed(tmp_path):
    proj, launcher = _project_layout(tmp_path)
    rc, out = _run(launcher, str(proj), "status")
    assert rc == 0 and json.loads(out)["argv"] == ["status"]


def test_unknown_subcommand_is_refused(tmp_path):
    proj, launcher = _project_layout(tmp_path)
    rc, out = _run(launcher, str(proj), "claims", "claim", "x.md")
    assert rc == 0
    assert out.startswith("CREW_ERROR:")
    assert "argv" not in out  # the engine never ran


def test_missing_arguments_are_reported(tmp_path):
    _, launcher = _project_layout(tmp_path)
    rc, out = _run(launcher)
    assert rc == 0 and out.startswith("CREW_ERROR:")


def test_missing_project_dir_is_reported(tmp_path):
    _, launcher = _project_layout(tmp_path)
    rc, out = _run(launcher, str(tmp_path / "nope"), "count")
    assert rc == 0 and out.startswith("CREW_ERROR:")


def test_missing_engine_is_reported(tmp_path):
    proj, launcher = _project_layout(tmp_path, engine=None)
    rc, out = _run(launcher, str(proj), "count")
    assert rc == 0 and out.startswith("CREW_ERROR:")
    assert "crew_hook.py" in out


def test_engine_failure_is_reported_not_silent(tmp_path):
    proj, launcher = _project_layout(tmp_path, engine="import sys\nsys.stderr.write('boom\\n')\nsys.exit(3)\n")
    rc, out = _run(launcher, str(proj), "count")
    assert rc == 0
    assert out.startswith("CREW_ERROR:")
    assert "boom" in out and "3" in out


def test_engine_empty_output_is_reported(tmp_path):
    proj, launcher = _project_layout(tmp_path, engine="pass\n")
    rc, out = _run(launcher, str(proj), "count")
    assert rc == 0 and out.startswith("CREW_ERROR:")


def test_version_plugin_layout(tmp_path):
    proj, _ = _project_layout(tmp_path)
    _, launcher = _plugin_layout(tmp_path, proj)
    rc, out = _run(launcher, str(proj), "version")
    assert rc == 0 and out.strip() == "v9.8.7"


def test_version_dev_repo_layout(tmp_path):
    proj, launcher = _project_layout(tmp_path)
    _write(proj / ".claude-plugin" / "plugin.json", json.dumps({"version": "1.2.3"}))
    rc, out = _run(launcher, str(proj), "version")
    assert rc == 0 and out.strip() == "v1.2.3"


def test_version_unknown(tmp_path):
    proj, launcher = _project_layout(tmp_path)
    rc, out = _run(launcher, str(proj), "version")
    assert rc == 0 and out.strip() == "unknown version"


def test_new_task_state_lists_tasks_count_and_team_flag(tmp_path):
    proj, launcher = _project_layout(tmp_path)
    _write(proj / "crew" / "TODO" / "a.md", "# A\n")
    _write(proj / "crew" / "TODO" / "INDEX.md", "index\n")
    _write(proj / "crew" / "CURRENT_TASKS" / "b.md", "# B\n")
    _write(proj / "crew" / "CLAUDE_CONTEXT" / "CREW_CONFIG.md", "remote_claims : true\n")
    rc, out = _run(launcher, str(proj), "new-task-state")
    assert rc == 0
    assert "TODO: a.md" in out
    assert "INDEX.md" not in out
    assert "CURRENT_TASKS: b.md" in out
    assert "PAUSED: (none)" in out
    assert "remote_claims: true" in out
    assert '"argv": ["count"]' in out  # the count JSON follows


def test_new_task_state_solo_project(tmp_path):
    proj, launcher = _project_layout(tmp_path)
    rc, out = _run(launcher, str(proj), "new-task-state")
    assert rc == 0 and "remote_claims: false" in out


def test_crew_root_found_from_a_subfolder_project_dir(tmp_path):
    proj, launcher = _project_layout(tmp_path)
    sub = proj / "src" / "pkg"
    sub.mkdir(parents=True)
    _write(proj / "crew" / "TODO" / "a.md", "# A\n")
    rc, out = _run(launcher, str(sub), "new-task-state")
    assert rc == 0 and "TODO: a.md" in out


def test_source_and_mirror_are_paired():
    sys.path.insert(0, str(REPO / "scripts" / "dev"))
    import verify_plugin_package as vpp
    assert (".claude/skills/crew-run.py", "skills/crew-run.py") in vpp.ENGINE_FILE_PAIRS
