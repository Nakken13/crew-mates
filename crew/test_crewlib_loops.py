# -*- coding: utf-8 -*-
"""Tests for crewlib/loops.py: hand-written transcripts, a real database. Each rule has a loop and a justified retry."""
import json
import pathlib
import sys

import pytest

CREW = pathlib.Path(__file__).resolve().parent
BENCH = CREW.parent / "scripts" / "dev" / "bench"
sys.path.insert(0, str(CREW))
from crewlib import loops, store, telemetry  # noqa: E402
from test_crewlib_telemetry import T0, Project, _call, project  # noqa: E402,F401

USAGE = (10, 20, 300, 40)  # 370 tokens a request


def bash(command, error=False, out="ok"):
    return "Bash", {"command": command}, error, out


def edit(before, after, file="a.py", error=False):
    return "Edit", {"file_path": file, "old_string": before, "new_string": after}, error, "ok"


def write(content, file="a.py"):
    return "Write", {"file_path": file, "content": content}, False, "ok"


def read(file="a.py", out="text", **data):
    return "Read", {"file_path": file, **data}, False, out


def agent(prompt="p", kind="Explore", error=False):
    return "Agent", {"subagent_type": kind, "prompt": prompt, "description": "d"}, error, "ok"


COMPACTION = "compaction"
FAIL = bash("pytest a.py", True)


def cd(folder, step):
    """The step, made from another folder."""
    return *step, folder


def _write(project, steps, session="s1", agent_id=None, start=0):
    """One request for each step."""
    lines = []
    for n, step in enumerate(steps):
        at, key = start + 10 * n + 1, f"{session}-{agent_id}-{start}-{n}"
        if step == COMPACTION:
            lines.append(project.line("system", at, session, subtype="compact_boundary"))
            continue
        tool, data, error, out, *cwd = step
        place = {"cwd": f"{project.root}/{cwd[0]}"} if cwd else {}
        lines += [project.answer(f"m-{key}", at, USAGE, [_call(f"t-{key}", tool, **data)], session=session) | place,
                  project.result(f"t-{key}", at + 1, out, error, session)]
    project.write(f"{session}/subagents/agent-{agent_id}.jsonl" if agent_id else f"{session}.jsonl", lines)


def _run(*args):
    out = loops.cli(list(args))
    assert out["ok"], out
    json.dumps(out, allow_nan=False)
    return out


def _found(out):
    return {name: rule["loops"] for name, rule in out["rules"].items() if rule["loops"]}


LOOPS = {
    "failing_command": [FAIL, read(), FAIL, bash("git log"), FAIL],
    "repeated_read": [read(offset=5, limit=9), bash("git log"), read(offset=5, limit=9), read(offset=5, limit=9)],
    "restored_edit": [edit("x", "y"), edit("y", "x"), bash("python run.py"), edit("x", "y"), edit("y", "x")],
    "full_suite": [bash("pytest -q"), bash("pytest | tail -5"), read(), bash("python -m pytest")],
    "repeated_agent": [agent(), agent()],
}
JUSTIFIED = {
    "failing_command": [
        [FAIL, edit("x", "y"), FAIL, edit("y", "z"), FAIL],
        [FAIL, FAIL, bash("sed -i s/a/b/ a.py"), FAIL],
        [FAIL, FAIL, bash("git checkout main"), FAIL],
        [FAIL, FAIL, bash("npm install"), FAIL],
        [FAIL, bash("pytest a.py"), FAIL, FAIL],  # flaky
        [FAIL, FAIL],
        [cd(folder, FAIL) for folder in "abc"],
        [FAIL, FAIL, ("EnterWorktree", {"path": "w"}, False, "ok"), FAIL],
        [FAIL, FAIL, ("mcp__blender__execute", {"code": "x"}, False, "ok"), FAIL],
        [FAIL, FAIL, bash("git bisect good"), FAIL],
        [bash("pytest a.py", True), bash("pytest b.py", True), bash("pytest c.py", True)]],
    "repeated_read": [
        [read(), read(), edit("x", "y"), read()],
        [read(), read(), read(out="other text")],
        [read(offset=1, limit=9), read(offset=10, limit=9), read(offset=19, limit=9)],
        [read(), read(), COMPACTION, read()],
        [read("a.pdf", pages=pages) for pages in ("1-5", "6-10", "11-15")],
        [read(), read(), bash("git switch b"), read()]],
    "restored_edit": [
        [edit("x", "y"), edit("y", "x"), edit("v", "w"), edit("w", "v")],  # breaks two places in turn to check a test
        [edit("x", "y"), edit("x", "y"), edit("y", "x"), edit("y", "x")],  # one undo of a change made in two places
        [edit("x", "y"), edit("x", "y"), edit("x", "y")],  # the same change in several places
        [edit("x", "y"), edit("y", "x"), bash("pytest a.py", True), edit("x", "y")],  # taken out once to see the test fail
        [edit("x", "y"), edit("y", "x"), bash("git checkout main"), edit("x", "y"), edit("y", "x")],
        [edit("x", "y"), edit("y", "x"), edit("x", "y"), edit("y", "x", error=True)],
        [edit("x", "y"), edit("y", "x"), edit("x", "y"), edit("y", "x", file="b.py")]],
    "full_suite": [
        [bash("pytest"), edit("x", "y"), bash("pytest"), bash("pytest")],
        [bash("pytest", True), bash("pytest"), bash("pytest", True)],
        [bash(f"python - <<'E'\nedit({n})\nE\npytest") for n in range(4)],  # each one edits a file, then runs the suite
        [bash(f"npx vitest run --shard={n}/3") for n in (1, 2, 3)],
        [bash("cd a && pytest"), bash("cd b && pytest"), bash("cd c && pytest")]],
    "repeated_agent": [
        [agent(), edit("x", "y"), agent()],
        [agent(error=True), agent()],
        [agent("p"), agent("q")]],
}


@pytest.mark.parametrize("rule", LOOPS)
def test_a_loop_is_found_by_its_rule_only(project, rule):
    _write(project, LOOPS[rule])
    assert _found(_run()) == {rule: 1}


@pytest.mark.parametrize("rule, steps", [(rule, steps) for rule, cases in JUSTIFIED.items() for steps in cases])
def test_a_justified_retry_is_not_a_loop(project, rule, steps):
    _write(project, steps)
    assert _found(_run()) == {}


def test_a_file_has_several_spellings(project):
    _write(project, [read("A:/p/a.py"), read("A:/p/./a.py"), read("A:/p/a.py", offset=1)])
    assert _found(_run()) == {"repeated_read": 1}


def test_a_failed_edit_changes_nothing(project):
    _write(project, [FAIL, edit("x", "y", error=True), FAIL, FAIL])
    assert _found(_run()) == {"failing_command": 1}


def test_a_file_written_whole_back_and_forth(project):
    _write(project, [write("x"), write("y")] * 2 + [write("x")])
    assert _found(_run()) == {"restored_edit": 1}


def test_a_failing_script_does_not_hide_its_own_loop(project):
    """`python x.py` may write files: that explains the retry of another command, not its own."""
    _write(project, [bash("python x.py", True)] * 3)
    assert _found(_run()) == {"failing_command": 1}


def test_a_compaction_belongs_to_its_conversation(project):
    _write(project, [read(), read(), COMPACTION, read()], agent_id="a1")
    _write(project, [FAIL])
    assert _found(_run()) == {}
    _write(project, [read(), read(), bash("git log"), read()], session="s2", start=200)
    _write(project, [COMPACTION], session="s2", agent_id="a2", start=215)
    assert _found(_run()) == {"repeated_read": 1}


def test_a_suite_that_may_have_edited_files_is_not_judged(project):
    _write(project, [bash("python edit.py; pytest")] * 3 + [bash("git log")])
    rule = _run()["rules"]["full_suite"]
    assert (rule["loops"], rule["state"], rule["not_judged"]) == (0, "partial", 3)


def test_a_notebook_edit_does_not_look_like_an_older_import(project):
    _write(project, LOOPS["restored_edit"] + [("NotebookEdit", {"notebook_path": "a.ipynb", "new_source": "x"}, False, "ok")])
    assert _run()["rules"]["restored_edit"]["state"] == "ok"


def test_two_conversations_do_not_add_up(project):
    _write(project, [FAIL, FAIL])
    _write(project, [FAIL, FAIL], agent_id="a1", start=100)
    _write(project, [FAIL, FAIL], session="s2", start=200)
    assert _found(_run()) == {}


def test_polling_is_listed_apart(project):
    _write(project, [bash("gh run view 5", True)] * 4 + [bash("git status")] * 3)
    out = _run()
    assert _found(out) == {} and out["total"]["tokens"]["value"] == 0
    assert (out["polling"]["loops"], out["polling"]["calls"], out["polling"]["tokens"]["value"]) == (2, 5, 5 * 370)


def test_tokens_are_those_of_the_repeats_and_count_once(project):
    # The suite fails four times: found by two rules
    _write(project, [bash("pytest", True)] * 4 + [read(f"{n}.py") for n in range(6)])
    out = _run()
    assert _found(out) == {"failing_command": 1, "full_suite": 1}
    assert out["total"]["loops"]["value"] == 1  # one series of calls
    assert out["rules"]["full_suite"]["tokens"] == {"value": 3 * 370, "n": 3, "kind": "heuristic"}
    assert out["total"]["tokens"]["value"] == 3 * 370
    assert out["total"]["share"] == {"value": 0.3, "n": 10, "kind": "heuristic"}
    assert (out["sessions"], out["total"]["sessions"]) == (1, 1)
    assert out["trigger"] == {"share": 0.03, "sessions": 50, "projects": 2, "reached_here": False}


def test_a_request_with_several_calls_is_shared_between_them(project):
    blocks = [[_call(f"t{n}-{i}", "Read", file_path=f"{i if i else 'same'}-{n if i else ''}") for i in range(2)] for n in range(3)]
    project.write("s1.jsonl", [line for n in range(3) for line in (
        project.answer(f"m{n}", 10 * n, USAGE, blocks[n]), project.result(f"t{n}-0", 10 * n + 1), project.result(f"t{n}-1", 10 * n + 1))])
    out = _run()
    assert _found(out) == {"repeated_read": 1} and out["total"]["tokens"]["value"] == 370


def test_the_period_is_limited(project):
    _write(project, LOOPS["failing_command"])
    day = store.DAY_SEC
    assert _found(_run("--since", telemetry._iso(T0 - day)))
    late = _run("--since", telemetry._iso(T0 + day))
    assert late["state"] == "empty" and late["total"]["share"]["kind"] == "unavailable"
    assert loops.cli(["--since", "soon"])["ok"] is False


def test_the_loops_can_be_found_again_by_hand(project):
    _write(project, LOOPS["failing_command"])
    (found,) = _run()["largest"]
    assert (found["rule"], found["session"], found["agent"], found["family"], found["calls"]) == ("failing_command", "s1", None, "pytest", 3)
    assert found["first"] < found["last"]


def test_calls_of_an_older_import_are_not_judged(project):
    _write(project, LOOPS["restored_edit"] + LOOPS["repeated_read"])
    telemetry.cli(["import"])
    with store.open(telemetry.tables) as st:
        st.write(lambda db: db.execute("UPDATE telemetry_tool SET changes = NULL, wrote = NULL, suite = NULL, before_hash = NULL, after_hash = NULL"))
    out = _run()
    assert out["rules"]["restored_edit"]["state"] == "unavailable" and out["rules"]["restored_edit"]["not_judged"] == 4
    assert out["rules"]["full_suite"]["state"] == "unavailable"
    assert _found(out) == {"repeated_read": 1}


def test_nothing_to_read_or_collection_off(project, monkeypatch):
    assert _run()["state"] == "empty"
    monkeypatch.setattr(telemetry, "_enabled", lambda: False)
    assert loops.cli([]) == {"ok": True, "state": "off"}


@pytest.mark.skipif(not BENCH.is_dir(), reason="benchmark not in this copy")
def test_no_false_positive_on_the_benchmark(project, monkeypatch):
    monkeypatch.syspath_prepend(str(BENCH))
    import traces
    specs = traces.load(BENCH / "fixtures")
    for name, form, spec in specs:
        traces.write(spec, form, project.root, project.base, f"{name}-{form}")
    out = _run()
    assert len(specs) == 22 and out["sessions"] >= 22 and _found(out) == {}
