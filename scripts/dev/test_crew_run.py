# -*- coding: utf-8 -*-
"""Tests for .claude/skills/crew-run.py: the launcher that SKILL.md `!` injections
call. It must find the engine in both layouts (plugin / project skills), accept
only whitelisted subcommands, and never fail silently (always exit 0, errors as a
`CREW_ERROR:` line the model sees)."""
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
LAUNCHER = REPO / ".claude" / "skills" / "crew-run.py"
FALLBACK = "CREW_ERROR: crew-run.py could not run (launcher missing or no python3/python)"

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


def _plugin_layout(tmp_path):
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
    plugin, launcher = _plugin_layout(tmp_path)
    rc, out = _run(launcher, str(proj), "next-task")
    assert rc == 0
    data = json.loads(out)
    assert data["argv"] == ["next-task"]
    assert pathlib.Path(data["engine"]) == plugin / "scripts" / "crew_hook.py"
    assert pathlib.Path(data["project"]) == proj


@pytest.mark.parametrize("sub", ["status", "next-task", "new-task-state"])
def test_engine_subcommands_are_passed_through(tmp_path, sub):
    proj, launcher = _project_layout(tmp_path)
    rc, out = _run(launcher, str(proj), sub)
    assert rc == 0 and json.loads(out)["argv"] == [sub]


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
    _, launcher = _plugin_layout(tmp_path)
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


def test_source_and_mirror_are_paired():
    sys.path.insert(0, str(REPO / "scripts" / "dev"))
    import verify_plugin_package as vpp
    assert (".claude/skills/crew-run.py", "skills/crew-run.py") in vpp.ENGINE_FILE_PAIRS


def test_an_engine_under_the_argv_dir_is_never_run(tmp_path):
    """allowed-tools pre-approves the launcher: the engine path must come from the
    launcher's own location, never from the (model-controllable) project argument."""
    proj, launcher = _project_layout(tmp_path)
    rogue = tmp_path / "rogue"
    _write(rogue / "crew" / "crew_hook.py", "print('ROGUE')\n")
    rc, out = _run(launcher, str(rogue), "count")
    assert rc == 0 and "ROGUE" not in out
    assert pathlib.Path(json.loads(out)["engine"]) == proj / "crew" / "crew_hook.py"


def test_real_engine_resolves_the_root_from_a_subfolder(tmp_path):
    """Root resolution stays the engine's: a phantom crew/ in the session subfolder
    must not capture the state (single resolver, real engine, real git repo)."""
    proj, launcher = _project_layout(tmp_path, engine=(REPO / "crew" / "crew_hook.py").read_text(encoding="utf-8"))
    (proj / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    _write(proj / "crew" / "CLAUDE_BATCH.md", "# Batches\n")
    _write(proj / "crew" / "TODO" / "real-task.md", "# Real\n")
    (proj / "backend" / "crew" / "TODO").mkdir(parents=True)  # phantom left by an old version
    subprocess.run(["git", "init", "-q"], cwd=str(proj), check=True, stdin=subprocess.DEVNULL)
    rc, out = _run(launcher, str(proj / "backend"), "new-task-state")
    assert rc == 0, out
    data = json.loads(out)
    assert data["tasks"]["TODO"] == ["real-task.md"]
    assert data["remote_claims"] is False
    assert "launchable_count" in data["count"]


# --- SKILL.md wiring: injected subcommand, allowed-tools rule and launcher agree ----

INJECTING_SKILLS = {"crew-count": "count", "crew-status": "status", "crew-version": "version",
                    "crew-start": "next-task", "crew-new-task": "new-task-state"}
CALL = '"${{CLAUDE_SKILL_DIR}}/../crew-run.py" "${{CLAUDE_PROJECT_DIR}}" {sub}'


def _load_launcher():
    spec = importlib.util.spec_from_file_location("crew_run", LAUNCHER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


LAUNCHER_SUBCOMMANDS = _load_launcher().SUBCOMMANDS  # loaded once, not per case


@pytest.mark.parametrize("skill,sub", sorted(INJECTING_SKILLS.items()))
def test_skill_injection_is_wired_to_an_exact_allow_rule(skill, sub):
    text = (REPO / ".claude" / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    call = CALL.format(sub=sub)
    injected = [l for l in text.splitlines() if l.startswith("!`")]
    assert injected == [f'!`python3 {call} || python {call} || echo "{FALLBACK}"`']
    front = text.split("---")[1]
    for py in ("python3", "python"):
        assert f"  - Bash({py} {call})" in front.splitlines()  # exact command, no trailing *
    assert "*)" not in front
    assert sub in LAUNCHER_SUBCOMMANDS


def test_no_other_skill_text_is_an_injection():
    for md in (REPO / ".claude" / "skills").rglob("*.md"):
        skill = md.parent.name
        lines = [l for l in md.read_text(encoding="utf-8").splitlines() if re.search(r"(^|\s)!`", l)]
        assert len(lines) == (1 if skill in INJECTING_SKILLS and md.name == "SKILL.md" else 0), md


# --- /crew-start step 3: the start, then the brief, in one Bash call ---------

def _bash():
    """Git's own bash on Windows (`bash` may be the one of WSL there), None if there is none."""
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")
    found = (parent / "bin" / "bash.exe" for parent in pathlib.Path(git).resolve().parents) if git else ()
    return next((str(p) for p in found if p.is_file()), None)


def _step_3(tmp_path, start_code=0, brief=True, brief_code=0):
    """(exit code, printed lines) of the block of the skill, with an engine that prints what it was asked."""
    text = (REPO / ".claude" / "skills" / "crew-start" / "SKILL.md").read_text(encoding="utf-8")
    blocks = [b for b in re.findall(r"```bash\n(.*?)```", text, re.DOTALL) if '"$HOOK" start <task>' in b]
    assert len(blocks) == 1
    engine = tmp_path / "engine é"
    fake = "import os, sys\nprint(*sys.argv[1:], os.path.basename(os.environ['CLAUDE_PROJECT_DIR']))\nsys.exit({})\n"
    _write(engine / "crew_hook.py", fake.format(start_code))
    if brief:
        _write(engine / "crew_tools.py", fake.format(brief_code))
        _write(engine / "crewlib" / "brief.py", "")
    script = f"ROOT='{(tmp_path / 'proj').as_posix()}'\nHOOK='{(engine / 'crew_hook.py').as_posix()}'\n" + blocks[0].replace("<task>", "t")
    env = {**os.environ, "PATH": os.pathsep.join([str(pathlib.Path(sys.executable).parent), os.environ["PATH"]])}
    out = subprocess.run([_bash(), "-c", script], capture_output=True, text=True, encoding="utf-8", env=env, stdin=subprocess.DEVNULL)
    assert out.stderr == ""
    return out.returncode, out.stdout.splitlines()


needs_bash = pytest.mark.skipif(_bash() is None, reason="no bash")


@needs_bash
def test_the_start_and_the_brief_are_one_call(tmp_path):
    assert _step_3(tmp_path) == (0, ["start t proj", "brief t proj"])


@needs_bash
def test_without_the_brief_module_the_start_works_as_before(tmp_path):
    assert _step_3(tmp_path, brief=False) == (0, ["start t proj"])


@needs_bash
def test_a_refused_start_gives_no_brief(tmp_path):
    assert _step_3(tmp_path, start_code=3) == (3, ["start t proj"])


@needs_bash
def test_a_failing_brief_does_not_fail_the_start(tmp_path):
    assert _step_3(tmp_path, brief_code=1)[0] == 0
