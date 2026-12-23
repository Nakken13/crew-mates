# -*- coding: utf-8 -*-
"""Tests for crew_tools.py (CLI of crew/crewlib) and its root resolution.
Every CLI test runs a real process on a copy of the package, in a path with a
space and an accent."""
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
from test_crew_hook import _two_checkouts  # noqa: E402

ECHO = "def cli(argv):\n    return {'ok': True, 'argv': argv, 'text': 'é✓'}\n"


@pytest.fixture
def engine(tmp_path):
    """<tmp>/mon projét/crew with the dispatcher, the hook and a package without any command."""
    crew = tmp_path / "mon projét" / "crew"
    (crew / "CLAUDE_CONTEXT").mkdir(parents=True)
    for name in ("crew_tools.py", "crew_hook.py"):
        shutil.copyfile(CREW / name, crew / name)
    (crew / "crewlib").mkdir()
    shutil.copyfile(CREW / "crewlib" / "__init__.py", crew / "crewlib" / "__init__.py")
    return crew


def _module(engine, name, text):
    (engine / "crewlib" / f"{name}.py").write_text(text, encoding="utf-8")


def _run(engine, *args, script="crew_tools.py", project=None, cwd=None):
    """(exit code, JSON printed on stdout, stderr)."""
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PROJECT_DIR", "PYTHONIOENCODING")}
    if project is not None:
        env["CLAUDE_PROJECT_DIR"] = str(project)
    p = subprocess.run([sys.executable, str(engine / script), *args], cwd=str(cwd or engine),
                       env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    return p.returncode, json.loads(p.stdout.decode("utf-8")), p.stderr.decode("utf-8", "replace")


def test_a_dropped_module_is_a_command(engine):
    _module(engine, "echo_it", ECHO)
    code, out, _ = _run(engine, "echo_it", "a b", "--é")
    assert code == 0
    assert out == {"ok": True, "argv": ["a b", "--é"], "text": "é✓"}


def test_unknown_command_lists_the_available_ones(engine):
    _module(engine, "echo_it", ECHO)
    _module(engine, "shared", "def helper():\n    return 1\n")  # no cli(): shared code, not a command
    code, out, _ = _run(engine, "nope")
    assert code == 1
    assert out["ok"] is False and "nope" in out["error"]
    assert out["commands"] == ["echo_it"]


def test_no_command_lists_the_available_ones(engine):
    code, out, _ = _run(engine)
    assert code == 1 and out["ok"] is False and "commands" in out


@pytest.mark.parametrize("name", ["../crew_hook", "os.path", "Echo", "", "__init__", "echo-it", "echo_it\n"])
def test_invalid_command_names_are_refused(engine, name):
    _module(engine, "echo_it", ECHO)
    code, out, _ = _run(engine, name)
    assert code == 1 and out["ok"] is False and out["commands"] == ["echo_it"]


@pytest.mark.parametrize("body", [
    "raise RuntimeError('boom')\ndef cli(argv):\n    return {}\n",       # on import
    "def cli(argv)\n    return {}\n",                                    # syntax error
    "def cli(argv):\n    raise RuntimeError('boom')\n",
    "import sys\ndef cli(argv):\n    sys.exit(2)\n",                     # argparse error
    "def cli(argv):\n    return {'x': object()}\n",                      # not serializable
    "def cli(argv):\n    return ['not a dict']\n",
    "def cli(argv):\n    return {'x': float('nan')}\n",                  # NaN is not JSON
])
def test_a_failing_module_gives_json_never_a_traceback_on_stdout(engine, body):
    _module(engine, "bad", body)
    _module(engine, "echo_it", ECHO)
    code, out, _ = _run(engine, "bad")
    assert code == 1 and out["ok"] is False and out["error"]
    assert out["commands"] == ["bad", "echo_it"]


def test_help_is_not_a_failure(engine):
    _module(engine, "helpy", "import argparse\ndef cli(argv):\n    argparse.ArgumentParser().parse_args(argv)\n")
    code, out, err = _run(engine, "helpy", "--help")
    assert (code, out) == (0, {"ok": True}) and "usage:" in err


def test_ok_false_exits_1_and_the_dict_is_printed_untouched(engine):
    _module(engine, "refuse", "def cli(argv):\n    return {'ok': False, 'error': 'no'}\n")
    assert _run(engine, "refuse")[:2] == (1, {"ok": False, "error": "no"})


def test_dict_without_ok_exits_0(engine):
    _module(engine, "report", "def cli(argv):\n    return {'n': 1}\n")
    assert _run(engine, "report")[:2] == (0, {"n": 1})


def test_a_module_that_ran_a_program_gives_its_exit_status_and_no_json(engine):
    _module(engine, "wrap", "def cli(argv):\n    return {'ok': False, 'exit_code': 130}\n")
    p = subprocess.run([sys.executable, str(engine / "crew_tools.py"), "wrap"], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=60)
    assert (p.returncode, p.stdout) == (130, b"")


def test_module_prints_never_corrupt_the_json(engine):
    _module(engine, "noisy", "def cli(argv):\n    print('debug')\n    return {'n': 1}\n")
    code, out, err = _run(engine, "noisy")
    assert (code, out) == (0, {"n": 1})
    assert "debug" in err


def test_unencodable_text_still_prints_valid_json(engine):
    """A lone surrogate (undecodable file name on Linux) must not crash the output."""
    _module(engine, "odd", "def cli(argv):\n    return {'name': 'a\\udc80'}\n")
    code, out, _ = _run(engine, "odd")
    assert code == 0 and out["name"] == "a\udc80"


ROOTS = ("import crewlib\ndef cli(argv):\n"
         "    return {'root': str(crewlib.project_root()), 'main': str(crewlib.main_root())}\n")


def _roots(engine, **kw):
    _module(engine, "roots", ROOTS)
    code, out, _ = _run(engine, "roots", **kw)
    assert code == 0, out
    return pathlib.Path(out["root"]).resolve(), pathlib.Path(out["main"]).resolve()


def test_root_from_a_subfolder_is_the_project(engine, tmp_path):
    proj = tmp_path / "autre projét"
    (proj / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    (proj / ".git").mkdir()
    sub = proj / "backend" / "src"
    sub.mkdir(parents=True)
    assert _roots(engine, project=sub, cwd=sub) == (proj.resolve(), proj.resolve())


def test_root_without_env_is_the_engine_project(engine, tmp_path):
    assert _roots(engine, cwd=tmp_path) == (engine.parent.resolve(), engine.parent.resolve())


def test_worktree_resolves_to_the_main_checkout(engine, tmp_path):
    main, wt = _two_checkouts(tmp_path / "dépôt é")
    assert _roots(engine, project=wt) == (wt.resolve(), main.resolve())


def test_the_hook_does_not_need_crewlib(engine):
    """Old manual clone without the package: the hook keeps working (D1)."""
    shutil.rmtree(engine / "crewlib")
    code, out, _ = _run(engine, "count", script="crew_hook.py", project=engine.parent, cwd=engine.parent)
    assert code == 0 and isinstance(out, dict)


@pytest.mark.skipif(os.name != "nt", reason="only Windows looks for a program in the current folder")
@pytest.mark.parametrize("code", [
    "import crew_hook; print(crew_hook._git_out('--version'))",
    "from crewlib import gitstate; print(gitstate._out('.', '--version'))",
    "import crew_update; print(crew_update._git('.', '--version').stdout)",
])
def test_a_git_exe_of_the_project_is_never_run(tmp_path, code):
    shutil.copyfile(pathlib.Path(os.environ["SystemRoot"]) / "System32" / "where.exe", tmp_path / "git.exe")
    # Claude Code sets this variable for what it starts, a terminal does not.
    env = {k: v for k, v in os.environ.items() if k.upper() != "NODEFAULTCURRENTDIRECTORYINEXEPATH"}
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env={**env, "PYTHONPATH": str(CREW)},
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert "git version" in out.stdout, out.stdout + out.stderr
