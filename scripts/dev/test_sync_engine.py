# -*- coding: utf-8 -*-
"""Tests for sync_engine.py: the mirrors (crew/ -> scripts/, .claude/ -> skills|agents)
are generated, never edited by hand."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import sync_engine as se

REPO = pathlib.Path(__file__).resolve().parents[2]

HOOK = "print('hook')\n"


def _write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


def _mini_repo(tmp_path, *, hook=HOOK, mirror_hook=None):
    _write(tmp_path, "crew/crew_hook.py", hook)
    if mirror_hook is not None:
        _write(tmp_path, "scripts/crew_hook.py", mirror_hook)
    _write(tmp_path, "crew/crew_update.py", "print('update')\n")
    _write(tmp_path, ".claude/skills/crew-start/SKILL.md", "start\n")
    _write(tmp_path, ".claude/agents/ceo.md", "ceo\n")
    return tmp_path


def test_hooks_are_mirrored_verbatim(tmp_path):
    root = _mini_repo(tmp_path)
    _write(root, "crew/spec_to_task_hook.py", "print('spec')\n")
    se.sync(root)
    assert (root / "scripts/crew_hook.py").read_text(encoding="utf-8") == HOOK
    assert (root / "scripts/spec_to_task_hook.py").read_text(encoding="utf-8") == "print('spec')\n"


def test_check_reports_drift_and_sync_repairs_it(tmp_path):
    root = _mini_repo(tmp_path, mirror_hook="stale\n")
    drift = se.sync(root, check=True)
    assert "scripts/crew_hook.py" in drift
    assert "scripts/crew_update.py" in drift          # missing mirror
    assert "skills/crew-start/SKILL.md" in drift
    assert "agents/ceo.md" in drift
    assert (root / "scripts/crew_hook.py").read_text(encoding="utf-8") == "stale\n"  # check never writes

    assert sorted(se.sync(root)) == sorted(drift)      # sync fixes exactly what drifted
    assert se.sync(root, check=True) == []
    assert (root / "agents/ceo.md").read_text(encoding="utf-8") == "ceo\n"


def test_crlf_only_difference_is_not_drift(tmp_path):
    root = _mini_repo(tmp_path)
    se.sync(root)
    p = root / "skills/crew-start/SKILL.md"
    p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
    assert se.sync(root, check=True) == []


def test_sync_removes_orphan_mirror_agents(tmp_path):
    root = _mini_repo(tmp_path)
    _write(root, "agents/gone.md", "orphan\n")
    assert "agents/gone.md" in se.sync(root, check=True)
    se.sync(root)
    assert not (root / "agents/gone.md").exists()


def _crewlib_repo(tmp_path):
    root = _mini_repo(tmp_path)
    _write(root, "crew/crew_tools.py", "print('tools')\n")
    _write(root, "crew/crewlib/__init__.py", "")
    _write(root, "crew/crewlib/dropped.py", "def cli(argv):\n    return {}\n")
    _write(root, "crew/crewlib/profiles/web.md", "web\n")
    _write(root, "crew/crewlib/notes.md", "not shipped\n")
    _write(root, "crew/crewlib/__pycache__/dropped.cpython-311.pyc", "bytecode")
    return root


def test_a_dropped_crewlib_module_is_mirrored_with_no_list_edit(tmp_path):
    root = _crewlib_repo(tmp_path)
    expected = {"scripts/crew_tools.py", "scripts/crewlib/__init__.py", "scripts/crewlib/dropped.py",
                "scripts/crewlib/profiles/web.md"}
    drift = se.sync(root, check=True)
    assert {rel for rel in drift if "crewlib" in rel or "crew_tools" in rel} == expected
    problems = "\n".join(se.vpp.check_mirrors(root))
    assert "dropped.py" in problems and "web.md" in problems

    se.sync(root)
    assert (root / "scripts/crewlib/dropped.py").read_bytes() == (root / "crew/crewlib/dropped.py").read_bytes()
    assert not (root / "scripts/crewlib/notes.md").exists()
    assert se.sync(root, check=True) == []


def test_skill_references_are_mirrored_with_no_list_edit(tmp_path):
    root = _mini_repo(tmp_path)
    _write(root, ".claude/skills/crew-start/references/rare.md", "rare\n")
    _write(root, ".claude/skills/private-skill/references/x.md", "not packaged\n")
    se.sync(root)
    assert (root / "skills/crew-start/references/rare.md").read_text(encoding="utf-8") == "rare\n"
    assert not (root / "skills/private-skill").exists()


def test_orphan_mirrors_are_reported_and_removed(tmp_path):
    root = _crewlib_repo(tmp_path)
    orphans = ["scripts/crewlib/gone.py", "scripts/crewlib/profiles/gone.md", "skills/crew-start/references/gone.md"]
    for rel in orphans:
        _write(root, rel, "orphan\n")
    problems = "\n".join(se.vpp.check_mirrors(root)).replace("\\", "/")
    drift = se.sync(root, check=True)
    for rel in orphans:
        assert rel in drift
        assert f"orphan mirror {(root / rel).as_posix()}" in problems
    se.sync(root)
    assert not [rel for rel in orphans if (root / rel).exists()]
    assert (root / "scripts/crewlib/dropped.py").exists()


def test_verifier_reports_a_missing_package():
    """Globs find nothing in an empty package: the entry files are required by name."""
    assert ("crew/crew_tools.py", "scripts/crew_tools.py") in se.vpp.CREW_SCRIPT_PAIRS
    assert ("crew/crewlib/__init__.py", "scripts/crewlib/__init__.py") in se.vpp.CREW_SCRIPT_PAIRS


def test_real_repo_has_no_mirror_drift():
    assert se.sync(REPO, check=True) == [], "run: python scripts/dev/sync_engine.py"
    assert se.vpp.check_mirrors(REPO) == []
