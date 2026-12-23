# -*- coding: utf-8 -*-
"""Tests for crewlib/efficiency.py: hand-written transcripts and events, a real database."""
import json
import pathlib
import re
import sys

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
import crew_hook as h  # noqa: E402
from crewlib import efficiency, events, store, telemetry  # noqa: E402
from test_crewlib_telemetry import T0, Project, _call, project  # noqa: E402,F401

DAY = store.DAY_SEC
OPUS, SONNET = "claude-opus-5-6", "claude-sonnet-5-6"


class World:
    """A project whose clock is set by `now` (seconds after T0)."""

    def __init__(self, project):
        self.project, self.now, self.count, self.lines = project, 2 * DAY, 0, {}

    def ask(self, at, session="s1", usage=(10, 20, 300, 40), model=OPUS, agent=None, kind="crew-mates:reviewer", tools=()):
        """One request; `tools`: (name, input, characters of output)."""
        self.count += 1
        n = self.count
        name = f"{session}/subagents/agent-{agent}.jsonl" if agent else f"{session}.jsonl"
        lines = self.lines.setdefault(name, [])
        lines.append(self.project.answer(f"m{n}", at, usage, [_call(f"t{n}-{i}", tool, **data) for i, (tool, data, _) in enumerate(tools)],
                                         model=model, session=session))
        lines += [self.project.result(f"t{n}-{i}", at, "x" * size, session=session) for i, (_, _, size) in enumerate(tools)]
        if agent:
            meta = self.project.folder() / name.replace(".jsonl", ".meta.json")
            meta.parent.mkdir(parents=True, exist_ok=True)
            meta.write_text(json.dumps({"agentType": kind}), encoding="utf-8")

    def turn(self, end, seconds, session="s1"):
        self.lines.setdefault(f"{session}.jsonl", []).append(
            self.project.line("system", end, session, subtype="turn_duration", durationMs=seconds * 1000))

    def log(self, *rows):
        for at, event, task, session in rows:
            assert events.record([(event, task, session, "Batch A")], at=T0 + at)

    def task(self, name, start, end, session="s1"):
        self.log((start, "start", name, session), (end, "close", name, session))

    def history(self, *entries):
        """(slug, body), newest first; and one request, as a report needs some usage."""
        self.ask(50)
        text = "# History\n\n" + "".join(f"## {slug} — 2026-12-01\n{body}\n\n" for slug, body in entries)
        (self.project.root / "crew" / "CLAUDE_CONTEXT" / "HISTORY.md").write_text(text, encoding="utf-8")

    def run(self, *args):
        for name, lines in self.lines.items():
            self.project.write(name, lines)
        out = efficiency.cli(list(args))
        json.dumps(out, allow_nan=False)
        lines = out.get("report", "").splitlines()
        assert len(lines) <= 30 and all(len(line) <= 120 for line in lines), out["report"]
        assert not re.search(r"saved|quota|[$€£]|\bUSD\b|\bEUR\b", out.get("report", ""), re.IGNORECASE)
        return out

    def rules(self, *args):
        return [a["rule"] for a in self.run(*args or ("all",))["advice"]]


@pytest.fixture
def world(project, monkeypatch):  # noqa: F811
    world = World(project)
    monkeypatch.setattr(h, "MAIN_ROOT", project.root)
    monkeypatch.setattr(h, "LOCKS_FILE", project.root / "crew" / "CLAUDE_CONTEXT" / "crew_lock.json")
    monkeypatch.setattr(events, "_now", lambda: T0 + world.now)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    return world


def _task(out, name):
    return next(t for t in out["tasks"] if t["task"] == name)


def _value(figure):
    return figure["value"]


def _values(out, name, model=OPUS):
    found = next(m for m in _task(out, name)["models"] if m["model"] == model)
    return {k: _value(v) for k, v in found["tokens"].items()}


# --- attribution ------------------------------------------------------------

def test_a_task_gets_the_usage_of_its_period_only(world):
    world.ask(5)
    world.ask(20, usage=(1, 2, 3, 4), tools=[("Bash", {"command": "git status"}, 50)])
    world.ask(30, usage=(1, 2, 3, 4))
    world.ask(500)
    world.task("a", 10, 100)
    out = world.run("all")
    assert _values(out, "a") == {"input": 2, "output": 4, "cache_read": 6, "cache_write": 8}
    task = _task(out, "a")
    assert _value(task["models"][0]["requests"]) == 2 and _value(task["models"][0]["context"]) == 8
    assert _value(task["tool_output"]) == 50
    assert (out["unattributed"]["outside"], out["unattributed"]["shared"]) == (2, 0)
    assert "(unattributed)" in out["report"]


def test_usage_shared_by_two_sessions_of_a_task_is_unattributed(world):
    world.log((0, "start", "a", "s1"), (100, "resume", "a", "s2"), (200, "pause", "a", "s2"), (300, "close", "a", "s1"))
    world.ask(50)
    world.ask(150)
    world.ask(160, session="s2")
    world.ask(250)
    for scope in ("all", "task"):
        out = world.run(scope)
        assert _value(_task(out, "a")["models"][0]["requests"]) == 2
        assert (out["unattributed"]["shared"], out["unattributed"]["outside"]) == (2, 0)


def test_two_tasks_open_in_one_session_share_their_usage(world):
    world.log((0, "start", "a", "s1"), (10, "start", "b", "s1"), (90, "close", "a", "s1"), (99, "close", "b", "s1"))
    world.ask(50)
    out = world.run("all")
    assert out["unattributed"]["shared"] == 1 and _task(out, "a")["models"] == []


@pytest.mark.parametrize("log", [
    [(0, "start", "a", "s1"), (5, "start", "b", "s1")],  # one killed session, two tasks
    [(0, "start", "a", "s1"), (5, "resume", "a", "s2"), (90, "close", "a", "s2")],  # two sessions, the first one killed
])
def test_the_last_request_of_a_killed_session_stays_shared(world, log):
    world.log(*log)
    world.ask(10)
    world.ask(20)
    out = world.run("all")
    assert (out["unattributed"]["shared"], out["unattributed"]["outside"]) == (2, 0)


def test_models_are_never_averaged_together(world):
    world.task("a", 0, 100)
    world.ask(10, usage=(0, 1, 1000, 0))
    world.ask(20, usage=(0, 1, 3000, 0), model=SONNET)
    out = world.run("all")
    assert {m["model"]: _value(m["context"]) for m in _task(out, "a")["models"]} == {OPUS: 1000, SONNET: 3000}
    assert "opus-5-6" in out["report"] and "sonnet-5-6" in out["report"]


def test_subagents_are_counted_but_left_out_of_the_average_context(world):
    world.task("a", 0, 100)
    world.ask(10, usage=(0, 1, 1000, 0))
    world.ask(20, usage=(0, 1, 9000, 0), agent="r1")
    world.ask(30, usage=(0, 1, 9000, 0), agent="r1")
    world.ask(40, usage=(0, 1, 9000, 0), agent="e1", kind="Explore")
    task = _task(world.run("all"), "a")
    assert _value(task["models"][0]["context"]) == 1000
    assert (_value(task["subagent_runs"]), _value(task["reviewer_runs"])) == (2, 1)


def test_active_time_is_cut_at_the_bounds_of_the_task(world):
    world.task("a", 100, 200)
    world.ask(110)
    world.turn(150, 100)  # 50 to 150
    world.turn(180, 20)
    active = _task(world.run("all"), "a")["active_ms"]
    assert active["value"] == 70_000 and active["kind"] == "estimated"


def test_active_time_is_measured_when_nothing_is_cut_and_unavailable_without_turns(world):
    world.task("a", 100, 200)
    world.task("b", 300, 400)
    world.ask(110)
    world.ask(310)
    world.turn(180, 20)
    out = world.run("all")
    assert _task(out, "a")["active_ms"] == {"value": 20_000, "n": 1, "kind": "measured"}
    assert _task(out, "b")["active_ms"]["kind"] == "unavailable"


def test_a_deduced_period_makes_the_figures_estimated(world):
    world.log((0, "start", "a", "s1"))  # never closed, and no lock: the session was killed
    world.ask(10)
    world.ask(20)
    out = world.run("all")
    task = _task(out, "a")
    assert task["state"] == "lost" and task["models"][0]["requests"] == {"value": 2, "n": 2, "kind": "estimated"}
    assert "a ≈" in out["report"]


def test_what_is_left_next_to_a_deduced_period_is_estimated_too(world):
    world.log((0, "start", "a", "s1"))
    world.ask(10)
    world.ask(-50)
    out = world.run("all")
    assert out["unattributed"]["kind"] == out["unattributed"]["models"][0]["requests"]["kind"] == "estimated"
    assert "(unattributed) ≈" in out["report"]


def test_unattributed_usage_is_shown_by_model(world):
    world.task("a", 0, 100)
    world.ask(500, usage=(0, 1, 1000, 0))
    world.ask(510, usage=(0, 1, 3000, 0), model=SONNET)
    lines = world.run("all")["report"].splitlines()
    n = next(n for n, line in enumerate(lines) if line.startswith("(unattributed)"))
    assert {"opus-5-6", "sonnet-5-6"} == {line[22:32].strip() for line in lines[n:n + 2]}


# --- quality ----------------------------------------------------------------

@pytest.mark.parametrize("review, expected", [
    ("Review: deep. Pass 1: 5 Minor, all fixed. Re-review: 1 Important, fixed.", True),
    ("Review: deep. Pass 1: 0 Critical, 0 Important, 2 Minor.", True),
    ("Review: deep. Pass 1: 1 Critical (x), 2 Minor. Re-review: closed.", False),
    ("Review: standard. 2 Important, fixed.", False),
    ("Review: deep. Pass 1: no findings. Cleanup run: 3 applied.", True),
    ("Review: deep. Pass 1: no Critical or Important finding.", True),
    ("Review: deep. Pass 1: a data loss bug, fixed, no other findings.", None),
    ("Review: standard. Two serious bugs fixed; no remaining issue.", None),
    ("Review: quick, own read of the diff.", None),
    ("No line about it: 3 Important files.", None),
])
def test_first_pass_is_read_from_the_history_entry(world, review, expected):
    world.task("a", 0, 100)
    world.history(("a", review))
    figure = _task(world.run("all"), "a")["first_pass"]
    assert figure["value"] is expected
    assert figure["kind"] == ("unavailable" if expected is None else "heuristic")


def test_a_history_title_is_read_as_the_hook_does(world):
    world.task("a", 0, 100)
    world.history(("`a.md` (second part)", "Review: standard. 1 Minor."))
    assert _task(world.run("all"), "a")["first_pass"]["value"] is True


def test_validated_needs_fourteen_days_without_reopening(world):
    world.task("a", 0, 100)
    world.history(("a", "What: x"))
    world.now = 14 * DAY + 99
    out = world.run("all")
    assert _task(out, "a")["validated"]["value"] is None and " early " in out["report"]
    world.now = 14 * DAY + 101
    assert _task(world.run("all"), "a")["validated"]["value"] is True


def test_a_reopened_task_is_not_validated(world):
    world.log((0, "start", "a", "s1"), (100, "close", "a", "s1"), (5 * DAY, "resume", "a", "s1"), (5 * DAY + 9, "close", "a", "s1"))
    world.history(("a", "What: x"))
    world.now = 60 * DAY
    task = _task(world.run("all"), "a")
    assert task["validated"]["value"] is False and task["reopened"]["value"] == 1


@pytest.mark.parametrize("status, expected", [("FAIL", False), ("BLOCKED", False), ("NOT RUN", False), ("PASS", True)])
def test_an_evidence_line_that_failed_prevents_validation(world, status, expected):
    world.task("a", 0, 100)
    world.history(("a", f"- tests: {status} — pytest"))
    world.now = 60 * DAY
    assert _task(world.run("all"), "a")["validated"]["value"] is expected


def test_declared_regressions_are_counted(world):
    world.task("a", 0, 100)
    world.task("ab", 200, 300)
    todo = world.project.root / "crew" / "TODO"
    todo.mkdir()
    (todo / "fix.md").write_text("# Fix\nRegression of: `a.md`\n", encoding="utf-8")
    world.history(("later", "Regression of: a"))
    out = world.run("all")
    assert _task(out, "a")["regressions"]["value"] == 2 and _task(out, "ab")["regressions"]["value"] == 0


# --- scopes -----------------------------------------------------------------

def test_week_leaves_out_older_tasks_and_keeps_a_task_whole(world):
    world.task("old", 0, 100)
    world.log((2 * DAY, "start", "a", "s1"), (9 * DAY, "close", "a", "s1"))
    world.ask(50)
    world.ask(2 * DAY + 5)
    world.ask(8 * DAY)
    world.now = 10 * DAY
    out = world.run("week")
    assert [t["task"] for t in out["tasks"]] == ["a"]
    assert _value(out["tasks"][0]["models"][0]["requests"]) == 2
    assert world.run()["scope"] == "week"


def test_task_is_the_one_of_the_session_else_the_latest_or_the_one_named(world, monkeypatch):
    world.task("a", 0, 100)
    world.task("b", 200, 300, session="s2")
    world.ask(50)
    assert [t["task"] for t in world.run("task")["tasks"]] == ["b"]
    assert [t["task"] for t in world.run("task", "a.md")["tasks"]] == ["a"]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert [t["task"] for t in world.run("task")["tasks"]] == ["a"]
    out = world.run("task", "zzz")
    assert not out["ok"] and "zzz" in out["error"]


def test_without_any_event_sessions_are_shown(world):
    world.ask(50)
    world.ask(60, session="s2", model=SONNET)
    out = world.run("all")
    assert out["view"] == "sessions" and out["tasks"] == []
    assert {s["session"] for s in out["sessions"]} == {"s1", "s2"}
    assert "s2" in out["report"] and "(unattributed)" not in out["report"]


def test_nothing_imported_gives_one_line(world):
    out = world.run("all")
    assert out["ok"] and out["state"] == "empty" and len(out["report"].splitlines()) == 1


def test_an_unavailable_store_gives_one_line_with_the_reason(world):
    world.ask(50)
    (world.project.root / "crew" / ".local").write_text("a file, not a folder", encoding="utf-8")
    out = world.run("all")
    assert out["ok"] and out["state"] == "unavailable"
    assert len(out["report"].splitlines()) == 1 and "local store unavailable" in out["report"]


def test_telemetry_turned_off(world, monkeypatch):
    monkeypatch.setattr(telemetry, "_enabled", lambda: False)
    out = world.run("all")
    assert out["ok"] and out["state"] == "off" and len(out["report"].splitlines()) == 1


# --- comparison -------------------------------------------------------------

def _closed(world, count, day, prefix, output):
    for n in range(count):
        at = day * DAY + n * 100
        world.task(f"{prefix}{n}", at, at + 50)
        world.ask(at + 10, usage=(1, output + n, 1, 1))


def test_no_comparison_below_eight_tasks_on_each_side(world):
    _closed(world, 8, 0, "old", 100)
    _closed(world, 7, 9, "new", 200)
    world.now = 10 * DAY
    out = world.run("week")
    assert out["comparison"]["enough_data"] is False and "not enough data" in out["report"]


def test_medians_are_compared_from_eight_tasks_with_their_quality(world):
    _closed(world, 8, 0, "old", 100)
    _closed(world, 9, 9, "new", 200)
    world.now = 10 * DAY
    out = world.run("week")
    model = out["comparison"]["models"][0]
    assert model["model"] == OPUS and (model["here"]["n"], model["before"]["n"]) == (9, 8)
    assert (model["here"]["output"]["value"], model["before"]["output"]["value"]) == (204, 103.5)
    assert "reopened" in out["report"] and "not enough data" not in out["report"]


def test_the_comparison_counts_the_reopened_tasks_its_medians_leave_out(world):
    _closed(world, 8, 0, "old", 100)
    _closed(world, 12, 9, "new", 200)
    for n in range(4):
        world.log((9 * DAY + 5000 + n * 100, "resume", f"new{n}", "s1"), (9 * DAY + 5050 + n * 100, "close", f"new{n}", "s1"))
    world.now = 10 * DAY
    out = world.run("week")
    here = out["comparison"]["models"][0]["here"]
    assert (here["n"], here["closed"], here["reopened"]["value"]) == (8, 12, 4)
    assert "reopened 0 → 4" in out["report"]


def test_the_longest_report_loses_no_figure_of_the_comparison(world):
    """Estimated medians, more models than fit and three pieces of advice at once."""
    for prefix, day in (("old", 0), ("new", 9)):
        for n in range(10):
            at, session = day * DAY + n * 100, f"{prefix}{n}"
            world.log((at, "start", f"{prefix}{n}", session), (at + 9, "pause", f"{prefix}{n}", session))
            world.log((at + 10, "resume", f"{prefix}{n}", session), (at + 50, "close", f"{prefix}{n}", "other"))
            world.ask(at + 20, session, usage=(999_000, 999_000, 999_000_000, 999_000_000), tools=[("Read", {"file_path": "/x"}, 20_000)])
            for r in range(3):
                world.ask(at + 5, session, agent=f"r{prefix}{n}-{r}")
    for n in range(5):
        world.ask(9 * DAY + 5000 + n, "s9", model=f"claude-model-{n}")
    world.now = 10 * DAY
    out = world.run("week")
    lines = out["report"].splitlines()
    first = next(n for n, line in enumerate(lines) if line.startswith("Earlier"))
    assert len(lines) == 30 and len(out["advice"]) == 3 and "≈" in lines[first + 1]
    assert not any("…" in line for line in lines[first:])


def test_one_task_is_never_compared_with_a_median(world):
    _closed(world, 9, 0, "old", 100)
    out = world.run("task")
    assert out["comparison"]["enough_data"] is False and "not enough data" in out["report"]


def test_sixteen_tasks_of_two_models_are_not_enough(world):
    for day, model in ((0, OPUS), (9, SONNET)):
        for n in range(8):
            at = day * DAY + n * 100
            world.task(f"d{day}-{n}", at, at + 50)
            world.ask(at + 10, model=model)
    world.now = 10 * DAY
    assert world.run("week")["comparison"]["enough_data"] is False


# --- advice -----------------------------------------------------------------

@pytest.mark.parametrize("context, fires", [(150_000, False), (150_001, True)])
def test_advice_long_sessions(world, context, fires):
    world.ask(10, usage=(0, 1, 1000, 0))
    world.ask(20, usage=(1, 1, context - 1, 0))
    assert ("long_sessions" in world.rules()) is fires


@pytest.mark.parametrize("runs, fires", [(2, False), (3, True)])
def test_advice_reviewer_runs(world, runs, fires):
    world.task("a", 0, 100)
    for n in range(runs):
        world.ask(10 + n, agent=f"r{n}")
    assert ("reviewer_runs" in world.rules()) is fires


def test_reviewer_runs_are_counted_for_each_closure(world):
    world.log((0, "start", "a", "s1"), (100, "close", "a", "s1"), (200, "resume", "a", "s1"), (300, "close", "a", "s1"))
    for n, at in enumerate((10, 20, 210, 220)):
        world.ask(at, agent=f"r{n}")
    assert "reviewer_runs" not in world.rules()


def test_reviewer_runs_of_a_closure_that_began_before_the_period_are_all_counted(world):
    world.log((0, "start", "a", "s1"), (100, "close", "a", "s1"), (DAY, "resume", "a", "s1"), (9 * DAY, "close", "a", "s1"))
    for n, at in enumerate((10, 2 * DAY, 2 * DAY + 5, 8 * DAY)):
        world.ask(at, agent=f"r{n}")
    world.now = 10 * DAY
    found = [a for a in world.run("week")["advice"] if a["rule"] == "reviewer_runs"]
    assert found and "1 of 1, up to 3 runs" in found[0]["evidence"]


@pytest.mark.parametrize("size, fires", [(20_000, False), (20_100, True)])
def test_advice_output_family(world, size, fires):
    rest = [("Bash", {"command": f"{name} x"}, (100_000 - size) // 5) for name in ("git status", "ls", "cat", "grep", "find")]
    world.ask(10, tools=[("Bash", {"command": "pytest -q"}, size), *rest])
    found = [a for a in world.run("all")["advice"] if a["rule"] == "output_family"]
    assert bool(found) is fires
    assert not fires or "pytest" in found[0]["evidence"]


def test_a_small_volume_of_output_gives_no_advice(world):
    world.ask(10, tools=[("Bash", {"command": "pytest -q"}, 5000)])
    assert "output_family" not in world.rules()


@pytest.mark.parametrize("session, gap, fires", [("s2", DAY - 1, True), ("s2", DAY + 1, False), ("s1", 60, False)])
def test_advice_file_read_by_several_sessions(world, session, gap, fires):
    world.ask(10, tools=[("Read", {"file_path": "/x/a.py"}, 10)])
    world.ask(10 + gap, session=session, tools=[("Read", {"file_path": "/x/a.py"}, 10)])
    assert ("shared_reads" in world.rules()) is fires


def test_shared_reads_are_counted_within_any_day_not_over_the_whole_time(world):
    for n, at in enumerate((0, 0.4, 0.8, 1.2, 1.6)):
        world.ask(10 + int(at * DAY), session=f"s{n}", tools=[("Read", {"file_path": "/x/a.py"}, 10)])
    found = next(a for a in world.run("all")["advice"] if a["rule"] == "shared_reads")
    assert "1, up to 3 sessions" in found["evidence"]


@pytest.mark.parametrize("context, fires", [(50_000, False), (50_001, True)])
def test_advice_first_request(world, context, fires):
    world.ask(10, usage=(0, 1, 0, context))
    world.ask(20, usage=(0, 1, 90_000, 0))
    assert ("first_request" in world.rules()) is fires


def test_the_first_request_of_an_older_session_is_not_looked_for_in_the_period(world):
    world.ask(10, usage=(0, 1, 0, 100))
    world.ask(9 * DAY, usage=(0, 1, 90_000, 0))
    world.now = 10 * DAY
    assert "first_request" not in world.rules("week")


def test_three_pieces_of_advice_at_most_with_evidence_and_one_action(world):
    world.task("a", 0, 100)
    for n in range(3):
        world.ask(10 + n, agent=f"r{n}")
    for session in ("s1", "s2"):
        world.ask(20, session=session, usage=(0, 1, 0, 200_000), tools=[("Read", {"file_path": "/x/a.py"}, 60_000)])
    out = world.run("all")
    assert len(out["advice"]) == 3 and out["more_advice"] == 2
    for advice in out["advice"]:
        assert advice["kind"] in ("measured", "heuristic") and advice["threshold"] and advice["action"] in out["report"]
        assert advice["evidence"] in out["report"]


# --- report -----------------------------------------------------------------

def test_a_full_report_stays_within_thirty_lines_and_120_columns(world):
    for n in range(20):
        name = f"a-task-with-a-very-long-name-{n}-" + "x" * 60
        at = 9 * DAY * (n % 2) + n * 1000
        world.task(name, at, at + 900)
        for m, model in enumerate((OPUS, SONNET, "claude-haiku-5-5-with-a-long-name")):
            world.ask(at + 10 + m, usage=(10 ** 9, 10 ** 9, 10 ** 9, 10 ** 9), model=model, tools=[("Read", {"file_path": "/x"}, 9000)])
        for r in range(3):
            world.ask(at + 50, agent=f"r{n}-{r}")
        world.turn(at + 800, 700)
    world.ask(5 * DAY, session="s2", tools=[("mcp__" + "y" * 90, {}, 900_000)])
    world.now = 10 * DAY
    for scope in ("all", "week", "task"):
        out = world.run(scope)  # checks the size
        assert out["advice"]
    assert "more" in world.run("all")["report"]


def test_models_that_do_not_fit_are_announced(world):
    world.task("a", 0, 100)
    for n in range(12):
        world.ask(10 + n, model=f"claude-model-{n}")
        world.ask(200 + n, model=f"claude-model-{n}")
    assert world.run("all")["report"].count("more in the JSON output") == 2


def test_every_figure_has_a_label(world):
    world.task("a", 0, 100)
    world.ask(10, tools=[("Bash", {"command": "ls"}, 5)])
    out = world.run("all")

    def figures(value):
        if isinstance(value, dict):
            if "value" in value:
                yield value
            else:
                for item in value.values():
                    yield from figures(item)
        elif isinstance(value, list):
            for item in value:
                yield from figures(item)

    found = list(figures(out))
    assert len(found) > 10
    assert {f["kind"] for f in found} <= {"measured", "estimated", "heuristic", "unavailable"}
    for word in ("measured", "estimated", "heuristic", "unavailable"):
        assert word in out["report"]
