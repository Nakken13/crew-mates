# -*- coding: utf-8 -*-
"""Tests for crewlib/route.py and its use by `start` and `close --phase pre`."""
import json
import pathlib
import re
import sys

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
import crew_hook as h  # noqa: E402
from crewlib import events, risk, route, store, telemetry  # noqa: E402
from test_crew_hook import _batch_md, _close_setup, _git, _put, _sec, _wr, repo  # noqa: E402,F401
from test_crewlib_efficiency import OPUS, SONNET, T0, World, project, world  # noqa: E402,F401

QUICK, STANDARD, DEEP = ("session", "inherit"), ("subagent", "sonnet"), ("subagent", "inherit")
# LIFECYCLE.md, § Subagent model routing, for R0 to R2.
EXPECTED = {
    "explore": [("subagent", "haiku")] * 3 + [("subagent", "sonnet")] * 2,
    "classify": [("subagent", "sonnet")] * 5,
    "implement": [("session", "inherit")] * 5,
    "review": [QUICK, QUICK, STANDARD, DEEP, DEEP],
    "re-review": [QUICK, QUICK, STANDARD, DEEP, DEEP],
    "consult": [DEEP] * 5,
}


def _task(repo, *lines, name="t.md", folder="CURRENT_TASKS"):  # noqa: F811
    _put(repo[1], folder, name, "\n".join(("# T", *lines, "- [x] done", "")))
    return name


# --- the table ---

def test_the_table_covers_every_phase():
    assert set(EXPECTED) == set(route.PHASES)


@pytest.mark.parametrize("phase, level", [(p, r) for p in EXPECTED for r in risk.LEVELS])
def test_every_phase_and_risk(phase, level):
    out = route.advise(phase, level)
    assert (out["strategy"], out["model"]) == EXPECTED[phase][risk.LEVELS.index(level)]
    assert out["effort"] in route.EFFORTS and out["effort"] != "max"
    assert out["why"] and level in out["why"][0]
    assert (out["risk"], out["risk_source"], out["source"]) == (level, "given", "advice")
    assert out["fallback"] == (None if out["model"] == "inherit" else "inherit")
    if level in ("R3", "R4"):
        assert out["model"] != "haiku"
        assert route.advise(phase, level, failures=["x"])["model"] != "haiku"


def test_unknown_phase_stays_in_the_session():
    out = route.advise("deploy", "R4")
    assert (out["strategy"], out["model"], out["effort"]) == ("session", "inherit", None)
    assert "deploy" in out["why"][0]


def test_no_dated_model_id():
    source = pathlib.Path(route.__file__).read_text(encoding="utf-8")
    assert not re.search(r"claude-(?:haiku|sonnet|opus|fable)|(?:haiku|sonnet|opus|fable)-\d|20\d{6}", source)


# --- risk not known yet ---

@pytest.mark.parametrize("lines, level", [
    (["Zone : `src/a.py`"], "R2"),                       # size not known: a normal change
    (["Zone : `docs/guide.md`"], "R0"),
    (["Zone : `docs/guide.md`, `hooks/x.py`"], "R4"),
    (["Zone : `src/{a,auth}/x.py`"], "R4"),
    (["Zone : `docs/guide.md`", "Risk: R3"], "R3"),
    (["Zone : `src/auth/`", "Risk: R1"], "R4"),           # never lowers
    ([], "R2"),
])
def test_risk_is_estimated_from_the_zone(repo, lines, level):  # noqa: F811
    out = route.advise("implement", None, _task(repo, *lines))
    assert (out["risk"], out["risk_source"]) == (level, "estimated")
    assert "estimated" in " ".join(out["why"])


def test_estimate_reads_the_batch_zone_and_the_risky_zones(repo):  # noqa: F811
    root, dirs, ctx = repo
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/billing/", "t.md")), encoding="utf-8")
    (ctx / "TESTS_POLICY.md").write_text("Risky zones: `src/billing/`\n", encoding="utf-8")
    assert route.advise("implement", None, _task(repo, folder="TODO"))["risk"] == "R3"


def test_without_a_task_the_risk_is_a_normal_change(repo):  # noqa: F811
    out = route.advise("review")
    assert out["risk"] == "R2" and "no zone" in " ".join(out["why"])
    out = route.advise("review", None, "nope")
    assert out["risk"] == "R2" and "nope" in " ".join(out["why"])


def test_a_task_already_classified_needs_no_model(repo):  # noqa: F811
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/a/", "t.md")), encoding="utf-8")
    _task(repo, folder="TODO")
    _task(repo, name="new.md", folder="TODO")
    out = route.advise("classify", "R2", "t")
    assert (out["strategy"], out["model"], out["effort"], out["fallback"]) == ("script", None, None, None)
    assert route.advise("classify", "R2", "new")["strategy"] == "subagent"


# --- lines of the task ---

@pytest.mark.parametrize("line, model, effort, source", [
    ("Model: opus", "opus", "medium", "user"),
    ("- **Model:** `sonnet` (small task)", "sonnet", "medium", "user"),
    ("ID: X · Model: haiku · Effort: high · Risk: R2", "haiku", "high", "user"),
    ("Modèle : session", "inherit", "medium", "user"),
    ("Model: claude-opus-5-6", "opus", "medium", "user"),
    ("Effort: max", "inherit", "max", "user"),
    ("Model: <alias>", "inherit", "medium", "advice"),
    ("Model:", "inherit", "medium", "advice"),
    ("<!-- Model: opus -->", "inherit", "medium", "advice"),
    ("```\nModel: opus\n```", "inherit", "medium", "advice"),
    ("Do not write Model: opus here", "inherit", "medium", "advice"),
])
def test_lines_of_the_task_win(line, model, effort, source):
    out = route.advise("implement", "R2", text=f"# T\n{line}\n")
    assert (out["model"], out["effort"], out["source"]) == (model, effort, source)
    assert out["strategy"] == "session"


def test_an_unknown_value_is_ignored_and_said():
    out = route.advise("implement", "R2", text="Model: gpt\nEffort: huge")
    assert (out["model"], out["effort"], out["source"]) == ("inherit", "medium", "advice")
    assert "gpt" in " ".join(out["why"]) and "huge" in " ".join(out["why"])


@pytest.mark.parametrize("phase", ["review", "re-review", "consult"])
def test_lines_of_the_task_never_weaken_a_judgment(phase):
    out = route.advise(phase, "R4", text="Model: sonnet\nEffort: low")
    assert (out["model"], out["effort"], out["source"]) == ("inherit", "high", "advice")
    assert "sonnet" in " ".join(out["why"]) and "low" in " ".join(out["why"])
    out = route.advise(phase, "R4", text="Model: opus\nEffort: xhigh")
    assert (out["model"], out["effort"], out["source"]) == ("opus", "xhigh", "user")


# --- escalation ---

@pytest.mark.parametrize("phase, level, model, effort", [
    ("explore", "R1", "sonnet", "low"),
    ("classify", "R2", "inherit", "medium"),
    ("review", "R2", "inherit", "medium"),
    ("implement", "R2", "inherit", "high"),
    ("implement", "R4", "inherit", "xhigh"),
])
def test_one_level_up_at_most(phase, level, model, effort):
    for failures in (["a"], ["a", "b"], ["a", "b", "c"]):
        out = route.advise(phase, level, failures=failures)
        assert (out["model"], out["effort"]) == (model, effort)


@pytest.mark.parametrize("failures", [
    ["AssertionError: 3 != 4", "AssertionError: 3 != 4"],
    ["a", "b", "a"],
    ["E  KeyError  at x.py:12 in 0.31s", "e keyerror at x.py:98 in 1.2s"],
    ["object at 0x7f3a, line 12", "object at 0x11bc, line 13"],
    ["src/a.tsx:3:14 timeout after 1.2 seconds", "src/a.tsx:9:1 timeout after 1.4 seconds"],
])
def test_the_same_failure_twice_asks_the_user(failures):
    out = route.advise("implement", "R2", failures=failures)
    assert (out["strategy"], out["model"], out["effort"], out["fallback"]) == ("ask the user", None, None, None)
    assert "same failure" in out["why"][-1]


@pytest.mark.parametrize("failures", [
    ["", ""], ["test_a fails: 3 != 4", "test_a fails: 3 != 5"], ["test_a1", "test_a2"], ["exit code:1", "exit code:2"],
    ['{"status":404}', '{"status":500}'], ["expected:3 got:4", "expected:3 got:9"], ["a.py:3 KeyError", "b.py:3 KeyError"]])
def test_other_failures_are_not_the_same(failures):
    assert route.advise("implement", "R2", failures=failures)["strategy"] == "session"


def test_escalation_keeps_what_the_user_chose():
    out = route.advise("implement", "R2", failures=["x"], text="Model: sonnet")
    assert (out["model"], out["effort"]) == ("sonnet", "high")
    out = route.advise("implement", "R2", failures=["x"], text="Model: sonnet\nEffort: low")
    assert out["strategy"] == "ask the user"


# --- closure ---

@pytest.mark.parametrize("level, size, line, model, effort", [
    ("R0", "quick", "", None, None),              # no subagent
    ("R1", "quick", "Model: opus", None, None),   # nothing to apply it to
    ("R2", "standard", "", "sonnet", "medium"),
    ("R2", "standard", "Model: opus", "opus", "medium"),
    ("R3", "standard", "", "inherit", "high"),
    ("R3", "deep", "", "inherit", "high"),        # big
    ("R1", "deep", "", "inherit", "high"),        # `review_floor`
    ("R4", "deep", "", "inherit", "high"),
])
def test_reviewer_of_a_closure(level, size, line, model, effort):
    out = h._close_route(route, level, size, "t.md", line)
    assert (out["review_model"], out["review_effort"]) == (model, effort)
    assert out["review_source"] == ("user" if line and model else "advice")
    assert ("Model" in " ".join(out["review_why"])) == (out["review_source"] == "user")
    assert ("treated as R4" in out["review_why"][0]) == (size == "deep" and level != "R4")


@pytest.mark.parametrize("path, lines, body, model, source", [
    ("hooks/x.py", 5, "", "inherit", "advice"),   # small, not harmless
    ("src/a/x.py", 60, "Model: opus", "opus", "user"),
])
def test_close_pre_gives_the_reviewer(repo, path, lines, body, model, source):  # noqa: F811
    root = _close_setup(repo, body=f"# T\n{body}\n\n- [x] done\n")
    _wr(root, path, lines)
    out = h.close_pre("t.md")
    assert (out["review_model"], out["review_source"]) == (model, source)


@pytest.mark.parametrize("broken", [False, True])
def test_close_pre_without_the_module(repo, monkeypatch, broken):  # noqa: F811
    root = _close_setup(repo)
    _wr(root, "src/a/x.py", 60)
    if broken:
        monkeypatch.setattr(route, "advise", lambda *a, **k: 1 / 0)
    else:
        monkeypatch.setitem(sys.modules, "crewlib.route", None)
    out = h.close_pre("t.md")
    assert out["ok"] and out["size"] == "standard"
    assert "review_model" not in out and "not advised" in out["review_why"][0]


def test_close_pre_without_the_risk_module(repo, monkeypatch):  # noqa: F811
    root = _close_setup(repo)
    _wr(root, "hooks/x.py", 5)
    monkeypatch.setitem(sys.modules, "crewlib.risk", None)
    out = h.close_pre("t.md")
    assert (out["risk"], out["size"], out["review_model"]) == (None, "deep", "inherit")


# --- start ---

@pytest.fixture
def ready(repo):  # noqa: F811
    root, dirs, _ = repo
    _git(root, "branch", "-M", "main")
    h.BATCH_FILE.write_text(_batch_md(_sec("A", "src/auth/", "a1.md")), encoding="utf-8")
    _put(dirs, "TODO", "a1.md", "# T\nEffort: medium\n- [ ] x\n")
    return repo


def test_start_gives_the_route_as_advice(ready):
    out = h.start_task("a1.md", "S1")
    assert out["ok"]
    got = out["route"]
    assert (got["phase"], got["strategy"], got["model"], got["effort"]) == ("implement", "session", "inherit", "medium")
    assert (got["risk"], got["risk_source"], got["source"]) == ("R4", "estimated", "user")
    assert h.start_task("a1.md", "S1")["route"] == got  # on resume too


def test_resume_reads_the_task_of_the_worktree(ready):
    root = ready[0]
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "tracked task")
    first = h.start_task("a1.md", "S1")
    live = pathlib.Path(first["worktree"]) / "crew" / "CURRENT_TASKS" / "a1.md"
    live.write_text("# T\nEffort: max\n- [ ] x\n", encoding="utf-8")
    again = h.start_task("a1.md", "S1")["route"]
    assert (first["route"]["effort"], again["effort"]) == ("medium", "max")


@pytest.mark.parametrize("older", [None, "## Batch Z\n\nZone : `src/z/`\n\n1. `z.md`\n"])
def test_a_worktree_without_the_batch_of_the_task_reads_the_main_one(ready, monkeypatch, tmp_path_factory, older):
    worktree = tmp_path_factory.mktemp("wt")
    if older:
        (worktree / "crew").mkdir()
        (worktree / "crew" / "CLAUDE_BATCH.md").write_text(older, encoding="utf-8")
    monkeypatch.setattr(h, "ROOT", worktree)
    monkeypatch.setattr(h, "BATCH_FILE", worktree / "crew" / "CLAUDE_BATCH.md")
    assert route.advise("review", None, "a1")["risk"] == "R4"
    assert route.advise("classify", "R2", "a1")["strategy"] == "script"


@pytest.mark.parametrize("broken", [False, True])
def test_start_without_the_module(ready, monkeypatch, broken):
    if broken:
        monkeypatch.setattr(route, "advise", lambda *a, **k: 1 / 0)
    else:
        monkeypatch.setitem(sys.modules, "crewlib.route", None)
    out = h.start_task("a1.md", "S1")
    assert out["ok"] and out["route"] is None


# --- what was advised and what was used ---

def _logged():
    with store.open(route.tables) as st:
        return st.read("SELECT session, task, phase, risk, model, effort, source FROM route_advice ORDER BY id")


def test_start_and_closure_record_the_advice_once(ready, monkeypatch):
    root = ready[0]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "S1")
    h.start_task("a1.md")
    h.start_task("a1.md")
    _git(root, "checkout", "-qb", "feat")
    _wr(root, "src/a/x.py", 60)
    for _ in range(2):
        assert h.close_cli(["a1", "--phase", "pre"])["review_model"] == "sonnet"
    assert _logged() == [("S1", "a1", "implement", "R4", "inherit", "medium", "user"),
                         ("S1", "a1", "review", "R2", "sonnet", "medium", "user")]


def test_nothing_is_recorded_when_telemetry_is_off(ready):
    (ready[2] / "CREW_CONFIG.md").write_text("telemetry : off\n", encoding="utf-8")
    assert h.start_task("a1.md", "S1")["route"]
    assert not _logged()


def test_a_store_that_fails_changes_nothing(ready, monkeypatch):
    monkeypatch.setattr(route, "record", lambda *a, **k: 1 / 0)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "S1")
    assert h.start_task("a1.md")["route"]
    assert h.close_cli(["a1", "--phase", "pre"])["ok"]


def _report(world, *args):  # noqa: F811
    for name, lines in world.lines.items():
        world.project.write(name, lines)
    out = route.cli(["report", *args])
    json.dumps(out, allow_nan=False)
    assert out["ok"], out
    return out["advice"]


def _record(at, task, phase, model, effort, session="s1"):
    advice = {"phase": phase, "risk": "R2", "model": model, "effort": effort, "source": "advice"}
    assert route.record(task, advice, session, at=T0 + at)


def test_report_compares_the_advice_with_the_transcripts(world):  # noqa: F811
    world.task("a", 10, 100)
    _record(10, "a", "implement", "inherit", "high")
    _record(50, "a", "review", "sonnet", "medium")
    world.ask(20)
    world.ask(60, agent="r1", model=SONNET)
    world.ask(61, agent="r1", model=SONNET)
    world.ask(62, agent="e1", kind="Explore", model=SONNET)
    world.ask(200)
    work, review = _report(world)
    assert work["used"] == [{"model": OPUS, "effort": "high", "requests": 1}]
    assert (work["model_followed"], work["effort_followed"]) == (None, True)
    assert review["used"] == [{"model": SONNET, "effort": "high", "requests": 2}]
    assert (review["model_followed"], review["effort_followed"]) == (True, False)
    assert review["advised"] == {"model": "sonnet", "effort": "medium"} and review["source"] == "advice"


def test_report_when_the_advice_was_not_followed(world):  # noqa: F811
    for n, (task, model) in enumerate((("a", "inherit"), ("b", None), ("c", "sonnet"), ("d", None))):
        start = 100 * n
        world.task(task, start, start + 90)
        _record(start + 1, task, "review", model, model and "high")
        world.ask(start + 5)
        if task in "ab":
            world.ask(start + 9, agent=f"r{n}", model=SONNET)
    got = {row["task"]: (row["model_followed"], row["effort_followed"]) for row in _report(world)}
    assert got == {"a": (False, True), "b": (False, None), "c": (None, None), "d": (True, None)}


def test_report_splits_the_usage_between_two_advices(world):  # noqa: F811
    world.task("a", 10, 100)
    world.task("b", 200, 300)
    _record(10, "a", "implement", "inherit", "medium")
    _record(50, "a", "implement", "opus", "high")
    _record(200, "b", "implement", "inherit", "high")
    world.ask(20, model=SONNET)
    world.ask(60)
    world.ask(210)
    rows = _report(world, "a")
    assert [[u["model"] for u in row["used"]] for row in rows] == [[SONNET], [OPUS]]


def test_command(repo):  # noqa: F811
    _task(repo, "Model: opus")
    out = route.cli(["advise", "implement", "--risk", "R1", "--task", "t", "--failure", "x"])
    assert out["ok"] and (out["model"], out["effort"], out["source"]) == ("opus", "high", "user")
    assert route.cli(["advise", "review", "--risk", "R2", "--failure", "x", "--failure", "x"])["strategy"] == "ask the user"


def test_report_reads_no_transcript_without_need(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(telemetry, "import_new", lambda *a: 1 / 0)
    assert _report(world) == []
    _record(10, "a", "implement", "inherit", "high")
    monkeypatch.setattr(telemetry, "_enabled", lambda: False)
    assert route.cli(["report"]) == {"ok": True, "state": "off", "advice": []}


def test_report_without_the_store(world, monkeypatch):  # noqa: F811
    _record(10, "a", "implement", "inherit", "high")
    monkeypatch.setattr(events, "intervals", lambda: {"ok": False, "error": "locked"})
    assert route.cli(["report"]) == {"ok": False, "error": "locked"}
