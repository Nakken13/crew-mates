# -*- coding: utf-8 -*-
"""Tests for crewlib/plan.py: real crew/ folders, schedules checked with the engine's own overlap rule."""
import itertools
import json
import os
import pathlib
import random
import subprocess
import sys
import time
import types

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
import crew_hook as h  # noqa: E402
from crewlib import plan, store  # noqa: E402
from test_crew_hook import _batch_md, _lock, _put, _sec  # noqa: E402
from test_crewlib_store import _cost, _loop, _read  # noqa: E402

GB = 1024 ** 3

# Structure of the V2 backlog: id | batch | complexity | risk | zone | blockers. `m:x` = module x, its test, its mirror.
BACKLOG = """
01 | foundation | M | 4 | crew/crew_tools.py m:__init__ scripts/dev/sync_engine.py | -
02 | foundation | M | 4 | m:store m:gitstate | 01
03 | foundation | S | 2 | m:config m:doctor | 02
04 | mods | S | 2 | hooks/mods/batch-eta-cost.ts hooks/mods.test.ts | -
05 | mods | S | 1 | hooks/mods/prompt-cache-control.ts hooks/mods/shared.ts hooks/register.ts hooks/mods.test.ts | 04
06 | mods | L | 3 | hooks/mods/output-digest.ts hooks/mods/shared.ts hooks/register.ts | 03 05 08 10
07 | mods | S | 2 | hooks/mods/crew-efficiency.ts hooks/register.ts hooks/mods/shared.ts | 05 12
08 | spike | S | 0 | docs/v2/CAPABILITY_MATRIX.md docs/v2/spikes/ | -
09 | telemetry | L | 3 | m:telemetry | 02
10 | telemetry | S | 1 | docs/v2/baseline/ m:telemetry | 09
11 | telemetry | M | 2 | scripts/dev/bench/ docs/v2/baseline/ | 09
12 | telemetry | M | 2 | m:efficiency | 10 14
13 | telemetry | S | 1 | m:loops | 10
14 | engine | M | 4 | crew/crew_hook.py m:events | 02
15 | engine | M | 4 | crew/crew_hook.py m:risk | 03 14
16 | engine | M | 4 | crew/crew_hook.py m:contracts crew/crewlib/profiles/ | 15
17 | engine | M | 4 | crew/crew_hook.py hooks/hooks.json | 08 16 23
18 | engine | M | 4 | crew/crew_hook.py m:route | 16
19 | context | L | 2 | m:index | 02
20 | context | M | 2 | m:context | 19
21 | context | M | 1 | scripts/dev/eval_context_recall.py docs/v2/context-recall.md | 20
22 | knowledge | L | 3 | m:knowledge | 02
23 | knowledge | M | 2 | m:checkpoint | 02
24 | prompts | S | 2 | .claude/agents/ agents/ | -
25 | prompts | S | 2 | .claude/agents/reviewer.md .claude/skills/crew-close-task/ | 24
26 | prompts | M | 2 | .claude/skills/crew-close-task/ .claude/skills/crew-new-task/ | 18 22 25
27 | prompts | M | 2 | .claude/skills/crew-start/ m:brief | 17 21 22 26
28 | planner | M | 2 | m:plan | 01
29 | planner | M | 4 | m:heavy | 02
30 | release | S | 3 | CHANGELOG.md README.md .claude-plugin/plugin.json | 04 05 24 25
31 | release | L | 3 | scripts/dev/test_v2_e2e.py docs/v2/e2e-results.md | 03 06 07 11 13 27 28 29
32 | release | S | 0 | README.md PRODUCT.md AGENTS.md | 30 31
33 | release | S | 3 | CHANGELOG.md README.md .claude-plugin/plugin.json | 31 32
"""


def _files(token):
    name = token.removeprefix("m:")
    return [token] if name == token else [f"crew/crewlib/{name}.py", f"crew/test_crewlib_{name}.py", f"scripts/crewlib/{name}.py"]


def _task(dirs, name, zone=(), blockers=(), size="M", risk=2, folder="TODO", extra=""):
    lines = [f"# {name}", f"ID: X · Priority: P1 · Risk: R{risk} (why) · Complexity: {size}" if size else "no metadata"]
    if zone:
        lines.append("Zone : " + ", ".join(f"`{z}`" for z in zone))
    if blockers:
        lines.append("Blocked by: " + ", ".join(f"`{b}.md`" for b in blockers))
    _put(dirs, folder, f"{name}.md", "\n".join(lines) + f"\n{extra}\n- [ ] x\n")


def _batches(**batches):
    """CLAUDE_BATCH.md from name=(zone, tasks)."""
    h.BATCH_FILE.write_text(_batch_md(*(_sec(name, "`, `".join(zone), *(f"{t}.md" for t in tasks))
                                        for name, (zone, tasks) in batches.items())), encoding="utf-8")


def _in_memory(monkeypatch, texts):
    """Serve {slug: text} as the TODO tasks, without files."""
    monkeypatch.setattr(h, "_task_names", lambda d: sorted(texts) if d == h.DIRS["TODO"] else [])
    monkeypatch.setattr(h, "_read_task", lambda path: texts.get(path.name, "") if path.parent == h.DIRS["TODO"] else "")


@pytest.fixture(autouse=True)
def plenty_of_memory(monkeypatch):
    monkeypatch.setattr(plan, "free_memory", lambda: 16 * GB)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """(root, task folders, CLAUDE_CONTEXT) of an empty project, without Git: the planner needs none."""
    root = tmp_path / "mon projét"
    ctx = root / "crew" / "CLAUDE_CONTEXT"
    folders = {name: root / "crew" / name for name in h.DIRS}
    for folder in (ctx, *folders.values()):
        folder.mkdir(parents=True, exist_ok=True)
    for name, value in {"ROOT": root, "MAIN_ROOT": root, "CREW": root / "crew", "DIRS": folders, "CTX": ctx,
                        "BATCH_FILE": root / "crew" / "CLAUDE_BATCH.md", "LOCKS_FILE": ctx / "crew_lock.json",
                        "LOCKS_MUTEX": ctx / ".crew_lock.mutex", "IGNORED_FILE": ctx / "crew_ignored.json"}.items():
        monkeypatch.setattr(h, name, value)
    return root, folders, ctx


@pytest.fixture
def dirs(project):
    return project[1]


@pytest.fixture
def backlog(dirs):
    batches = {}
    for line in BACKLOG.strip().splitlines():
        number, batch, size, risk, zone, blockers = (part.strip() for part in line.split("|"))
        paths = [f for token in zone.split() for f in _files(token)]
        _task(dirs, f"t{number}", paths, [f"t{b}" for b in blockers.split() if b != "-"], size, risk)
        zones, tasks = batches.setdefault(batch, (dict(), []))
        zones.update(dict.fromkeys(paths))
        tasks.append(f"t{number}")
    _batches(**batches)
    return dirs


def _slots(result):
    return {t["task"]: (t["start"], t["end"]) for s in result["schedule"] for t in s["tasks"]}


def _together(result):
    """Pairs of tasks that run at the same time."""
    slots = _slots(result)
    return {frozenset((a, b)) for a, b in itertools.combinations(slots, 2)
            if slots[a][0] < slots[b][1] and slots[b][0] < slots[a][1]}


def _not_planned(result):
    return {t["task"]: t["reason"] for t in result["not_planned"]}


# --- critical path ----------------------------------------------------------

def test_critical_path_of_the_v2_backlog_equals_the_hand_computed_one(backlog):
    path = plan.plan(2)["critical_path"]
    assert path["tasks"] == [f"t{n}" for n in ("01", "02", "14", "15", "16", "18", "26", "27", "31", "32", "33")]
    assert path["units"] == 22


def test_v2_backlog_is_planned_whole_and_in_dependency_order(backlog):
    for sessions in (1, 2, 4):
        r = plan.plan(sessions)
        slots = _slots(r)
        assert len(slots) == 33 and not r["not_planned"]
        for name in slots:
            for blocker in h.task_blockers(f"{name}.md"):
                assert slots[blocker[:-3]][1] <= slots[name][0]
    assert plan.plan(1)["length"] == 64


@pytest.mark.parametrize("size, units", [("S", 1), ("M", 2), ("L", 4), (None, 2), ("XL", 2)])
def test_weight_comes_from_the_complexity_line(dirs, size, units):
    _task(dirs, "a", ["a.py"], size=size)
    assert plan.plan(1)["critical_path"] == {"tasks": ["a"], "units": units, "label": "estimated"}


# --- schedule ---------------------------------------------------------------

def test_a_pure_chain_recommends_one_session(dirs):
    for i in range(6):
        _task(dirs, f"c{i}", [f"f{i}/"], [f"c{i - 1}"] if i else [])
    r = plan.plan(4)
    assert r["recommended_sessions"] == 1 and len(r["schedule"]) == 1
    assert "idle" in r["why"]


def test_independent_tasks_keep_the_sessions_asked(dirs):
    for i in range(8):
        _task(dirs, f"i{i}", [f"f{i}/"])
    r = plan.plan(4)
    assert (r["recommended_sessions"], r["length"]) == (4, 4)


def test_longest_remaining_path_goes_first(dirs):
    _task(dirs, "a-short", ["a/"], size="L")
    _task(dirs, "b-long", ["b/"], size="S")
    _task(dirs, "c-next", ["c/"], ["b-long"], size="L")
    assert _slots(plan.plan(1))["b-long"] == (0, 1)


def test_an_r4_task_does_not_run_beside_a_task_of_the_same_folder(dirs):
    _task(dirs, "a-risky", ["src/a.py"], risk=4)
    _task(dirs, "b-near", ["src/b.py"])
    _task(dirs, "c-far", ["lib/c.py"])
    together = _together(plan.plan(2))
    assert together and frozenset(("a-risky", "b-near")) not in together


@pytest.mark.parametrize("risky, near", [("infra/Dockerfile", "infra/deploy.yml"), ("cfg/.env", "cfg/s.py"),
                                         ("src/*.py", "src/a.ts"), ("Makefile", "README.md"), ("real", "real/a.py")])
def test_the_folder_of_a_zone_without_an_extension(project, risky, near):
    (project[0] / "real").mkdir()
    _task(project[1], "a", [risky], risk=4)
    _task(project[1], "b", [near])
    assert not _together(plan.plan(2))


def test_batches_whose_zones_overlap_do_not_run_together(dirs):
    """The engine reserves the zone of the whole batch, not only the one of the task."""
    _task(dirs, "a", ["x/"])
    _task(dirs, "b", ["shared/"])
    _batches(One=(["x/", "shared/"], ["a"]), Two=(["shared/"], ["b"]))
    r = plan.plan(2)
    assert not _together(r)
    group, = r["grouping"]
    assert group["between"] == ["Batch One", "Batch Two"] and group["mandatory"] is True


def test_metadata_may_be_bold(dirs):
    _put(dirs, "TODO", "a.md", "# a\n**Risk**: R4 · **Complexity**: L\nZone : `s/a.py`\n")
    _task(dirs, "b", ["s/b.py"])
    r = plan.plan(2)
    assert r["critical_path"]["units"] == 4 and not _together(r)


def test_two_ordinary_tasks_of_the_same_folder_may_run_together(dirs):
    _task(dirs, "one", ["src/a.py"], risk=3)
    _task(dirs, "two", ["src/b.py"])
    assert _together(plan.plan(2)) == {frozenset(("one", "two"))}


def test_a_session_continues_with_the_closest_task(dirs):
    _task(dirs, "a1", ["a/x.py"], size="L")
    _task(dirs, "b1", ["b/x.py"], size="L")
    _task(dirs, "b2", ["b/y.py"], size="M")
    _task(dirs, "a2", ["a/y.py"], size="S")
    sessions = [{t["task"] for t in s["tasks"]} for s in plan.plan(2)["schedule"]]
    assert sorted(map(sorted, sessions)) == [["a1", "a2"], ["b1", "b2"]]


def test_no_schedule_runs_overlapping_zones_together(dirs, monkeypatch):
    """200 random graphs, checked with the engine's rule rather than the planner's."""
    rng = random.Random(28)
    folders = {"a/": ["a"], "a/b/": ["a/b"], "a/b/c.py": ["a/b"], "a/{b,d}/": ["a/b", "a/d"], "a/d/e.py": ["a/d"],
               "ab/": ["ab"], "f.py": [""], "g/h.py": ["g"], "g/i.py": ["g"], "g/": ["g"], "k/l/m.py": ["k/l"], "n": [""]}
    paths = list(folders)
    texts = {}
    _in_memory(monkeypatch, texts)
    parallel = 0
    for _ in range(200):
        texts.clear()
        zones, risks, waits = {}, {}, {}
        for i in range(rng.randint(2, 14)):
            name = f"t{i:02}"
            zones[name] = rng.sample(paths, rng.randint(1, 3))
            risks[name] = rng.randint(0, 4)
            waits[name] = rng.sample(sorted(waits), min(len(waits), rng.choice((0, 0, 1, 2))))
            texts[f"{name}.md"] = (f"Risk: R{risks[name]} · Complexity: {rng.choice('SML')}\nZone : "
                                   + ", ".join(f"`{z}`" for z in zones[name])
                                   + ("\nBlocked by: " + ", ".join(waits[name]) if waits[name] else ""))
        r = plan.plan(rng.choice((2, 4)))
        slots = _slots(r)
        assert set(slots) == set(zones)
        inside = {n: {f for z in zones[n] for f in folders[z]} for n in zones}
        together = _together(r)
        parallel += len(together)
        for a, b in map(tuple, together):
            assert not any(h._path_overlaps(x, y) for x in zones[a] for y in zones[b]), (zones[a], zones[b])
            assert 4 not in (risks[a], risks[b]) or inside[a].isdisjoint(inside[b])
        assert all(slots[w][1] <= slots[n][0] for n in slots for w in waits[n])
    assert parallel > 100  # the property was really exercised


# --- tasks left out ---------------------------------------------------------

def test_a_cycle_is_reported_and_the_rest_is_planned(dirs):
    _task(dirs, "x", ["x/"], ["y"])
    _task(dirs, "y", ["y/"], ["x"])
    _task(dirs, "after", ["z/"], ["x"])
    _task(dirs, "free", ["w/"])
    r = plan.plan(2)
    assert r["cycles"] == [["x", "y"]]
    assert set(_slots(r)) == {"free"}
    assert set(_not_planned(r)) == {"x", "y", "after"}
    assert "x" in _not_planned(r)["after"]
    assert "x → y → x" in r["report"]


def test_tasks_without_a_zone_are_listed_apart(dirs):
    _task(dirs, "lost")
    _task(dirs, "known", ["a/"])
    r = plan.plan(1)
    assert r["no_zone"] == ["lost"] and set(_slots(r)) == {"known"}
    assert "lost" in r["report"]


def test_a_task_without_its_own_zone_takes_the_one_of_its_batch(dirs):
    _task(dirs, "a")
    _task(dirs, "b", ["src/x.py"])
    _batches(One=(["src/"], ["a"]), Two=(["src/x.py"], ["b"]))
    r = plan.plan(2)
    assert r["no_zone"] == [] and not _together(r)


def test_a_paused_task_is_not_planned_holds_no_zone_and_still_blocks(dirs):
    _task(dirs, "parked", ["a/"], folder="PAUSED")
    _task(dirs, "same-zone", ["a/"])
    _task(dirs, "waits", ["b/"], ["parked"])
    r = plan.plan(2)
    assert _slots(r) == {"same-zone": (0, 2)}
    assert _not_planned(r)["parked"] == "paused"
    assert "parked" in _not_planned(r)["waits"]


def test_a_running_task_starts_the_plan_even_if_its_blocker_is_open(dirs):
    _task(dirs, "blocker", ["a/"], size="L")
    _task(dirs, "started", ["b/"], ["blocker"], folder="CURRENT_TASKS", size="S")
    r = plan.plan(1)
    assert r["running"] == ["started"] and _slots(r)["started"] == (0, 1)


def test_a_running_task_without_a_zone_is_still_running(dirs):
    _task(dirs, "started", folder="CURRENT_TASKS")
    r = plan.plan(1)
    assert r["running"] == r["no_zone"] == ["started"]
    assert "Already running" not in r["report"]


def test_a_brace_with_an_empty_member(dirs):
    _task(dirs, "a", ["{,src/x.py}"])
    assert set(_slots(plan.plan(1))) == {"a"}


def test_an_absolute_zone_is_never_looked_up_on_disk(dirs, monkeypatch):
    """`//host/x` would wait for the network."""
    looked = []
    monkeypatch.setattr(plan.os.path, "isdir", lambda path: looked.append(path))
    assert plan._folder("//nohost/x") == "//nohost" and looked == []


def test_a_batch_with_a_template_placeholder_is_ignored(dirs):
    _task(dirs, "a", ["a/"])
    _task(dirs, "closed", ["b/"])
    h.BATCH_FILE.write_text("## Batch <name>\n\nZone : `<files>`\n\n1. `a.md`\n2. ~~`closed.md`~~\n", encoding="utf-8")
    r = plan.plan(1)
    assert _slots(r) == {} and "placeholder" in _not_planned(r)["a"] and "closed" not in _not_planned(r)


def test_a_task_locked_by_a_live_session_is_running(project):
    _, dirs, ctx = project
    _task(dirs, "a-free", ["a/"], size="L")
    _task(dirs, "held", ["b/"], size="S")
    _lock(ctx, "S1", ["held.md"])
    assert plan.plan(1)["running"] == ["held"]


def test_a_draft_is_not_planned(dirs):
    _task(dirs, "d", ["a/"], extra="Status: 📝 draft")
    r = plan.plan(1)
    assert "draft" in _not_planned(r)["d"] and not _slots(r)


def test_other_developers_tasks_and_claims_are_left_out(dirs, monkeypatch):
    for name in ("bobs", "mine", "clash", "claimed", "neighbour"):
        _task(dirs, name, [f"{name}/"])
    _batches(C=(["claimed/", "neighbour/"], ["claimed", "neighbour"]))
    monkeypatch.setattr(h, "claims_enabled", lambda: True)
    monkeypatch.setattr(h, "load_ignored", lambda: {"bobs.md"})
    monkeypatch.setattr(h, "_claims_identity", lambda: "me")
    monkeypatch.setattr(h, "_claims_local", lambda: ("tip", {
        "far.md": {"status": "current", "owner": "carol", "zone": ["clash/sub/"]},
        "claimed.md": {"status": "current", "owner": "carol", "zone": []}}))
    monkeypatch.setattr(h, "_claims_expire", lambda tasks, now: tasks)
    monkeypatch.setattr(h, "claims_fetch", lambda: pytest.fail("no network"))
    r = plan.plan(2)
    assert set(_slots(r)) == {"mine"}
    assert all("carol" in _not_planned(r)[t] for t in ("clash", "claimed", "neighbour"))
    assert "bobs" in _not_planned(r)


def test_nothing_to_plan(dirs):
    r = plan.plan(2)
    assert r["ok"] and r["recommended_sessions"] == 0 and r["schedule"] == []


# --- grouping ---------------------------------------------------------------

def test_overlapping_zones_in_two_batches_must_be_grouped(dirs):
    _task(dirs, "a", ["src/"])
    _task(dirs, "b", ["src/x.py"], ["a"])
    _batches(One=(["src/"], ["a"]), Two=(["src/x.py"], ["b"]))
    group, = plan.plan(2)["grouping"]
    assert group["between"] == ["Batch One", "Batch Two"] and group["mandatory"] is True
    assert group["tasks"] == ["a", "b"]
    assert {"overlapping zones", "direct dependency"} <= set(group["reasons"])


def test_same_folder_or_dependency_alone_suggests_nothing(dirs):
    _task(dirs, "a", ["src/a.py"])
    _task(dirs, "b", ["src/b.py"], ["a"])
    assert plan.plan(2)["grouping"] == []


def test_tasks_of_the_same_batch_are_not_suggested_again(dirs):
    _task(dirs, "a", ["src/a.py"])
    _task(dirs, "b", ["src/a.py"])
    _batches(One=(["src/"], ["a", "b"]))
    assert plan.plan(2)["grouping"] == []


def test_files_that_change_together_suggest_an_optional_grouping(dirs, monkeypatch):
    _task(dirs, "a", ["m/a.py", "m/a2.py"])
    _task(dirs, "b", ["n/b.py"])
    _task(dirs, "c", ["o/c.py", "o/c2.py", "o/c3.py"])
    monkeypatch.setattr(plan, "_cochanges", lambda files: {
        ("m/a.py", "n/b.py"): 5, ("m/a2.py", "n/b.py"): 3, ("n/b.py", "o/c.py"): 9, ("m/a.py", "o/c2.py"): 1})
    group, = plan.plan(2)["grouping"]
    assert group["between"] == ["a", "b"] and group["mandatory"] is False
    assert group["reasons"] == ["files that change together"]


def test_tasks_of_one_batch_planned_together_are_reported(dirs):
    _task(dirs, "a", ["x/"])
    _task(dirs, "b", ["y/"])
    _batches(One=(["x/", "y/"], ["a", "b"]))
    r = plan.plan(2)
    assert r["to_split"] == ["Batch One"] and "Batch One" in r["report"]


# --- index ------------------------------------------------------------------

def _fake_index(monkeypatch, migrations=(["CREATE TABLE t(x)"],)):
    calls = []
    module = types.SimpleNamespace(tables=lambda: store.Tables("index", list(migrations)),
                                   cochanges=lambda files: calls.append(set(files)) or {("a", "b"): 4})
    monkeypatch.setitem(sys.modules, "crewlib.index", module)
    monkeypatch.setattr(sys.modules["crewlib"], "index", module, raising=False)
    return module, calls


def test_the_index_is_not_created_by_the_planner(dirs, monkeypatch):
    _, calls = _fake_index(monkeypatch)
    assert plan._cochanges({"a", "b"}) == {} and calls == []
    assert not store.local_dir().exists()


def test_an_index_already_there_is_used(dirs, monkeypatch):
    module, calls = _fake_index(monkeypatch)
    with store.open(module.tables) as st:
        assert st.ok
    assert plan._cochanges({"a", "b"}) == {("a", "b"): 4} and calls == [{"a", "b"}]


def test_an_index_of_another_version_is_left_alone(dirs, monkeypatch):
    module, _ = _fake_index(monkeypatch)
    with store.open(module.tables) as st:
        assert st.ok
    _, calls = _fake_index(monkeypatch, (["CREATE TABLE t(x)"], ["CREATE TABLE u(x)"]))
    assert plan._cochanges({"a"}) == {} and calls == []


def test_an_index_that_fails_does_not_stop_the_plan(dirs, monkeypatch):
    module, _ = _fake_index(monkeypatch)
    with store.open(module.tables) as st:
        assert st.ok
    module.cochanges = lambda files: 1 / 0
    assert plan._cochanges({"a"}) == {}


def test_without_the_index_module(dirs, monkeypatch):
    monkeypatch.setitem(sys.modules, "crewlib.index", None)
    monkeypatch.delattr(sys.modules["crewlib"], "index", raising=False)
    assert plan._cochanges({"a"}) == {}


# --- memory -----------------------------------------------------------------

@pytest.mark.parametrize("free, state", [(3.9 * GB, "low"), (4 * GB, "ok"), (None, "unavailable")])
def test_memory_advice(dirs, monkeypatch, free, state):
    monkeypatch.setattr(plan, "free_memory", lambda: free)
    r = plan.plan(1)
    assert r["memory"]["state"] == state
    assert ("new session" in r["report"]) is (state == "low")
    assert r["memory"]["label"] == ("unavailable" if free is None else "measured")


def test_linux_memory():
    assert plan._linux_free("MemTotal: 16 kB\nMemFree:   1 kB\nMemAvailable:    2048 kB\n") == 2048 * 1024
    assert plan._linux_free("MemTotal: 16 kB\n") is None


def test_macos_memory():
    text = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:      10.\nPages active:  99.\n"
            "Pages inactive:   20.\nPages speculative:   5.\n")
    assert plan._macos_free(text) == 35 * 16384
    assert plan._macos_free("nothing") is None


@pytest.mark.skipif(sys.platform not in ("win32", "linux", "darwin"), reason="other systems give no figure")
def test_free_memory_of_this_machine():
    out = subprocess.run([sys.executable, "-c", "from crewlib import plan; print(plan.free_memory())"], cwd=str(CREW),
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert 0 < int(out.stdout) < 2 ** 50, out.stderr


# --- command ----------------------------------------------------------------

def test_the_command_changes_nothing_under_crew(backlog, project):
    root = project[0]

    def state():
        return {p.relative_to(root).as_posix(): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in (root / "crew").rglob("*")}
    before = state()
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(root)}
    out = subprocess.run([sys.executable, str(CREW / "crew_tools.py"), "plan", "--sessions", "4"], cwd=str(root), env=env,
                         stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    r = json.loads(out.stdout.decode("utf-8"))
    assert out.returncode == 0 and r["ok"] and r["asked_sessions"] == 4 and len(_slots(r)) == 33
    assert state() == before


def test_sessions_are_1_2_or_4(dirs):
    assert plan.cli([])["asked_sessions"] == 2
    with pytest.raises(SystemExit):
        plan.cli(["--sessions", "3"])


def test_500_tasks_fast_with_a_short_report(dirs):
    """The worst shapes at once: a long chain, many tasks on the same file, cycles, no zone."""
    for i in range(500):
        zone = [] if i % 50 == 0 else ["same/file.py", f"m{i}/a.py", f"m{i}/b.py"] if i % 2 else [f"n{i % 40}/", f"p{i}.py"]
        blockers = [f"t{i - 1:03}"] if 0 < i < 200 else [f"t{i ^ 1:03}"] if i >= 480 else []
        _task(dirs, f"t{i:03}", zone, blockers, risk=i % 5)
    start = time.process_time()  # not the clock: other sessions may be using the machine
    r = plan.plan(4)
    assert time.process_time() - start < 2
    assert len(r["report"].splitlines()) <= 25 and max(map(len, r["report"].splitlines())) < 600


def _pairs():
    names, groups = [f"t{i:03}" for i in range(350)], {}
    near = {name: set() for name in names}
    for i, one in enumerate(names):
        for two in names[i + 1:]:
            near[one].add(two)
            near[two].add(one)
            groups.setdefault(tuple(sorted((one, two))), []).append((one, two))


def test_500_batches_on_the_same_file(dirs):
    for i in range(500):
        _task(dirs, f"t{i:03}", ["same/file.py"], risk=4)
    _batches(**{f"B{i}": (["same/file.py"], [f"t{i:03}"]) for i in range(500)})
    files = 2 * sorted(pathlib.Path(dirs["TODO"]).glob("t*.md"))
    (r, *_), cost = _cost(lambda: plan.plan(4), lambda: (_loop(), _pairs(), _read(files)))
    assert cost < 6.4  # measured: 2.2 to 3.5; three times slower: 6.5 or more
    assert r["grouping_total"] == 500 * 499 // 2 and len(r["grouping"]) == plan.MAX_GROUPS


def test_a_chain_longer_than_the_recursion_limit(dirs, monkeypatch):
    texts = {f"t{i:04}.md": f"Zone : `z{i}/`\n" + (f"Blocked by: `t{i - 1:04}.md`" if i else "") for i in range(1500)}
    _in_memory(monkeypatch, texts)
    assert plan.plan(1)["critical_path"]["units"] == 3000
