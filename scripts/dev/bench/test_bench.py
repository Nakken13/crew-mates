# -*- coding: utf-8 -*-
"""Tests for the offline benchmark: fixtures, runner, comparison, sanitizer. No time is measured here."""
import copy
import json
import pathlib
import shutil
import sys
import tempfile

import pytest

BENCH = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BENCH))
import run  # noqa: E402
import sanitize  # noqa: E402
import traces  # noqa: E402
from crewlib import commands, telemetry  # noqa: E402

CATEGORIES = {"docs-update", "simple-fix", "frontend-component", "multi-file-refactor", "backend-feature", "algorithm-change",
              "database-migration", "cross-stack-feature", "design-heavy-screen", "multi-session-work", "investigation"}


# --- fixtures ---------------------------------------------------------------

def test_the_11_categories_exist_in_both_cache_forms():
    assert {name for name, _, _ in traces.load()} == CATEGORIES
    assert sorted((name, form) for name, form, _ in traces.load()) == sorted((c, f) for c in CATEGORIES for f in ("cold", "warm"))


@pytest.mark.parametrize("name, form, spec", traces.load(), ids=lambda v: v if isinstance(v, str) else "")
def test_reads_dominate_when_warm_and_writes_when_cold(name, form, spec):
    known = traces.expected(spec, form)
    if form == "warm":
        assert known["cache_read"] > known["cache_write"]
    else:
        assert known["cache_write"] > known["cache_read"]


def test_a_cold_trace_waits_longer_than_the_cache_lifetime(tmp_path):
    name, _, spec = traces.load()[0]
    for form, ok in (("cold", lambda gap: gap > 3600), ("warm", lambda gap: gap < 300)):
        lines = [json.loads(x) for p in traces.write(spec, form, tmp_path / form, tmp_path / "cfg", name) for x in p.read_text("utf-8").splitlines()]
        first = {}
        for x in lines:
            if x["type"] == "assistant":
                first.setdefault(x["message"]["id"], telemetry._time(x["timestamp"]))
        times = sorted(first.values())
        assert all(ok(b - a) for a, b in zip(times, times[1:]))


# --- runner -----------------------------------------------------------------

@pytest.fixture
def bench(tmp_path):
    """A copy of the bench folder, free to edit, that finds the engine of this repository."""
    folder = tmp_path / "bench"
    shutil.copytree(BENCH, folder, ignore=shutil.ignore_patterns("__pycache__", "test_*"))
    collector = folder / "scorers" / "scorer_collector.py"
    text = collector.read_text("utf-8")
    assert "COPIES = 6 " in text
    collector.write_text(text.replace("COPIES = 6 ", "COPIES = 1 "), encoding="utf-8")  # its time does not matter here
    return folder


def _scorer(bench, name, text):
    (bench / "scorers" / f"scorer_{name}.py").write_text(text, encoding="utf-8")


def _only(bench, *names):
    for path in (bench / "scorers").glob("scorer_*.py"):
        if path.stem.removeprefix("scorer_") not in names:
            path.unlink()


def _one_fixture(bench):
    for path in (bench / "fixtures").glob("*.json"):
        if path.stem != "simple-fix":
            path.unlink()


def test_the_collector_finds_every_known_total(bench):
    _only(bench, "collector")
    result = run.run_all(bench)["scorers"]["collector"]
    assert result["status"] == "ok", result
    assert set(result["fixtures"]) == {f"{name}/{form}" for name, form, _ in traces.load()} | {"import"}
    assert {name: f for name, f in result["fixtures"].items() if f["score"] != 1} == {}


def test_a_changed_expected_total_is_named_and_exits_1(bench, tmp_path, capsys):
    _only(bench, "collector")
    _one_fixture(bench)
    reference = tmp_path / "ref.json"
    assert run.main(["--out", str(reference)], bench) == 0
    spec = bench / "fixtures" / "simple-fix.json"
    data = json.loads(spec.read_text("utf-8"))
    data["expected"]["output"] += 1
    spec.write_text(json.dumps(data), encoding="utf-8")
    capsys.readouterr()
    assert run.main(["--compare", str(reference), "--machine", "another, so that times are ignored"], bench) == 1
    out, err = capsys.readouterr()
    problems = json.loads(out)["compare"]["problems"]
    assert len(problems) == 2 and all("collector" in p and "simple-fix" in p for p in problems)
    assert "simple-fix/warm" in err


def test_a_scorer_found_by_glob_a_missing_module_and_a_crash(bench, capsys):
    _only(bench)
    _scorer(bench, "good", "def score(bench):\n    print('noise')\n    return {'f': {'score': 1.0, 'size': 3}}\n")
    _scorer(bench, "later", "REQUIRES = 'no_such_module'\ndef score(bench):\n    raise AssertionError\n")
    assert run.main([], bench) == 0
    got = json.loads(capsys.readouterr().out)["scorers"]
    assert got["good"]["fixtures"] == {"f": {"score": 1.0, "size": 3}}
    assert got["later"]["status"] == "skipped" and "no_such_module" in got["later"]["reason"]

    _only(bench)
    _scorer(bench, "broken", "REQUIRES = 'telemetry'\nimport no_such_dependency\n")
    _scorer(bench, "exits", "import os\ndef score(bench):\n    os._exit(0)\n")
    _scorer(bench, "empty", "def score(bench):\n    return {}\n")
    _scorer(bench, "odd", "def score(bench):\n    return {'f': {'score': float('nan')}}\n")
    assert run.main([], bench) == 1
    got = json.loads(capsys.readouterr().out)["scorers"]
    assert {name: r["status"] for name, r in got.items()} == {
        "broken": "failed", "exits": "failed", "empty": "failed", "odd": "failed"}
    assert "no_such_dependency" in got["broken"]["error"]


def test_a_scorer_works_in_its_own_project_and_not_in_the_real_one(bench, capsys, monkeypatch, tmp_path):
    _only(bench)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "real"))
    _scorer(bench, "where", "import os\nfrom crewlib import store\ndef score(bench):\n"
            "    inside = bench.work in store.local_dir().parents and os.environ['CLAUDE_CONFIG_DIR'].startswith(str(bench.work))\n"
            "    return {'f': {'score': float(inside)}}\n")
    assert run.main([], bench) == 0
    assert json.loads(capsys.readouterr().out)["scorers"]["where"]["fixtures"]["f"]["score"] == 1


def test_a_real_project_above_the_temporary_folder_is_left_alone(bench, monkeypatch, tmp_path):
    """The engine looks for its project upwards: it must stop at the temporary one."""
    real = tmp_path / "real"
    for folder in (".git", "crew/CLAUDE_CONTEXT", "crew/.local", "tmp"):
        (real / folder).mkdir(parents=True)
    (real / "crew/.local/crew.db").write_text("precious")
    monkeypatch.setattr(tempfile, "tempdir", str(real / "tmp"))
    _only(bench, "collector")
    _one_fixture(bench)
    assert run.run_all(bench)["scorers"]["collector"]["status"] == "ok"
    assert [p.name for p in (real / "crew/.local").iterdir()] == ["crew.db"]
    assert (real / "crew/.local/crew.db").read_text() == "precious"


def test_a_scorer_does_not_run_when_the_engine_is_in_another_project(bench, monkeypatch, tmp_path):
    script = bench / "scorers" / "scorer_x.py"
    script.write_text("def score(bench):\n    raise AssertionError('must not run')\n", encoding="utf-8")
    monkeypatch.setattr(sys, "path", list(sys.path))
    with pytest.raises(RuntimeError, match="not the temporary project"):  # this process: the engine is in the repository
        run._child(script, tmp_path, tmp_path / "out.json")


@pytest.mark.parametrize("second, code", [(1.0, 0), (5.0, 1)])
def test_a_worse_time_is_measured_a_second_time(bench, tmp_path, capsys, second, code):
    """The machine may just have been busy: only a time that is worse twice counts."""
    _only(bench)
    _scorer(bench, "slow", "import pathlib\ndef score(bench):\n"
            f"    runs = pathlib.Path({str(tmp_path / 'runs')!r})\n"
            "    n = len(runs.read_text()) if runs.exists() else 0\n"
            "    runs.write_text('x' * (n + 1))\n"
            f"    return {{'f': {{'score': 1, 'time_s': [1.0, 5.0, {second}][n]}}}}\n")
    reference = tmp_path / "ref.json"
    assert run.main(["--out", str(reference)], bench) == 0
    capsys.readouterr()
    out = tmp_path / "second.json"
    assert run.main(["--compare", str(reference), "--out", str(out)], bench) == code
    assert json.loads(out.read_text("utf-8"))["scorers"]["slow"]["fixtures"]["f"]["time_s"] == second
    assert json.loads(capsys.readouterr().out)["scorers"]["slow"]["fixtures"]["f"]["time_s"] == second
    assert (tmp_path / "runs").read_text() == "xxx"


def test_a_reference_is_never_replaced(bench, tmp_path):
    _only(bench)
    _scorer(bench, "good", "def score(bench):\n    return {'f': {'score': 1}}\n")
    out = tmp_path / "ref.json"
    assert run.main(["--out", str(out)], bench) == 0
    before = out.read_bytes()
    with pytest.raises(SystemExit):
        run.main(["--out", str(out)], bench)
    assert out.read_bytes() == before


def test_out_is_checked_before_the_run_and_never_holds_a_failure(bench, tmp_path, monkeypatch):
    _only(bench)
    _scorer(bench, "broken", "def score(bench):\n    raise ValueError\n")
    assert run.main(["--out", str(tmp_path / "ref.json")], bench) == 1
    assert not (tmp_path / "ref.json").exists()
    monkeypatch.setattr(run, "run_all", lambda *a: pytest.fail("ran for nothing"))
    with pytest.raises(SystemExit) as stop:
        run.main(["--out", str(tmp_path / "missing" / "ref.json")], bench)
    assert stop.value.code == 2


# --- comparison -------------------------------------------------------------

REFERENCE = {"format": 1, "machine": "m1", "scorers": {
    "s": {"status": "ok", "fixtures": {"f": {"score": 0.9, "size": 100, "time_s": 1.0}}}, "later": {"status": "skipped", "reason": "x"}}}


def _changed(machine="m1", **values):
    now = copy.deepcopy(REFERENCE)
    now["machine"] = machine
    now["scorers"]["s"]["fixtures"]["f"].update(values)
    return now


@pytest.mark.parametrize("values, bad", [
    ({}, False), ({"score": 0.89}, True), ({"score": 1.0}, False),
    ({"size": 110}, False), ({"size": 111}, True), ({"size": 10}, False),
    ({"time_s": 1.1}, False), ({"time_s": 1.2}, True), ({"time_s": 9, "machine": "m2"}, False),
    ({"size": 111, "machine": "m2"}, True), ({"size": None}, True),
])
def test_what_counts_as_worse(values, bad):
    problems = run.compare(_changed(**values), REFERENCE)["problems"]
    assert bool(problems) == bad
    assert all(p.startswith("s: f: ") for p in problems)


def test_a_size_that_was_zero_and_grows_is_worse():
    reference = _changed(size=0)
    assert run.compare(_changed(size=5), reference)["problems"]
    assert not run.compare(reference, reference)["problems"]


def test_times_of_another_machine_are_said_to_be_ignored():
    assert "m2" in run.compare(_changed("m2"), REFERENCE)["notes"][0]


def test_new_and_missing_entries():
    now = copy.deepcopy(REFERENCE)
    now["scorers"]["s"]["fixtures"]["g"] = {"score": 0}
    now["scorers"]["later"] = {"status": "ok", "fixtures": {"h": {"score": 1}}}
    assert run.compare(now, REFERENCE) == {"problems": [], "new": ["later: h", "s: g"], "notes": []}
    assert len(run.compare(REFERENCE, now)["problems"]) == 2  # no longer measured
    del now["scorers"]["s"]
    assert run.compare(now, REFERENCE)["problems"] == ["s: f: no longer measured"]


def test_an_unusable_reference_is_an_error(tmp_path, bench):
    for text in ("{", "[]", '{"format": 99, "scorers": {}}'):
        (tmp_path / "ref.json").write_text(text, encoding="utf-8")
        with pytest.raises(SystemExit) as stop:
            run.main(["--compare", str(tmp_path / "ref.json")], bench)
        assert stop.value.code == 2


# --- sanitizer --------------------------------------------------------------

SECRETS = ["planted-prompt", "planted-path", "planted-command", "planted-output", "planted-tool", "planted-key", "planted-branch",
           "planted-agent", "planted-model", "planted-type", "planted-version", "planted-effort", "planted-é", "424242424242"]


def _trace():
    base = {"sessionId": "planted-path-session", "cwd": "C:/planted-path", "gitBranch": "planted-branch", "version": "2.1.356"}
    usage = {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 40,
             "cache_creation": {"ephemeral_1h_input_tokens": 40, "ephemeral_5m_input_tokens": 0}}
    call = {"type": "tool_use", "id": "toolu_0123456789abcdef", "name": "Bash",
            "input": {"command": "pytest planted-path/planted-command -q", "description": "planted-prompt"}}
    other = {"type": "tool_use", "id": "toolu_x123456789abcdef", "name": "mcp__planted-tool__go", "input": {"planted-key": 424242424242, "é": "planted-é"}}
    read = {"type": "tool_use", "id": "toolu_y123456789abcdef", "name": "Read", "input": {"file_path": "planted-path", "offset": 3}}
    return [
        {"type": "user", "timestamp": "2026-12-01T10:00:00.000Z", **base, "message": {"role": "user", "content": "planted-prompt " * 9}},
        {"type": "assistant", "timestamp": "2026-12-01T10:01:00.500Z", **base, "effort": "high",
         "message": {"id": "msg_0123456789abcdef", "role": "assistant", "model": "claude-opus-5-6", "content": [call, other, read], "usage": usage}},
        {"type": "user", "timestamp": "2026-12-01T10:02:00.000Z", **base, "toolUseResult": {"C:/planted-path": ["planted-output"]},
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "toolu_0123456789abcdef", "content": "planted-output\n" * 50, "is_error": True}]}},
        {"type": "planted-type", "timestamp": "planted-prompt", "version": "2-planted-version", "effort": "planted-effort",
         "model": "claude-planted-model", "agentType": "planted-agent", "subtype": "planted-type", "role": "planted-type"},
    ]


def _raw(lines):
    return [json.dumps(line, ensure_ascii=False).encode("utf-8") + b"\n" for line in lines]


def test_nothing_planted_survives():
    text = b"".join(sanitize.sanitize(_raw(_trace()) + [b"not json planted-prompt\n"])[0]).decode("utf-8")
    assert [s for s in SECRETS if s in text or s in json.dumps(json.loads(text.splitlines()[0]), ensure_ascii=False)] == []
    assert "planted" not in text and "2026-12-01" not in text and "é" not in text


def test_sizes_links_gaps_and_figures_are_kept():
    lines, dropped = sanitize.sanitize(_raw(_trace()) + [b"not json\n"])
    before, after = _trace(), [json.loads(line) for line in lines]
    assert dropped == 1 and len(after) == len(before)
    assert after[1]["message"]["usage"] == before[1]["message"]["usage"]
    call, result = after[1]["message"]["content"][0], after[2]["message"]["content"][0]
    assert call["id"] == result["tool_use_id"] != "toolu_0123456789abcdef"
    assert call["name"] == "Bash" and result["is_error"] is True and after[1]["message"]["content"][2]["input"]["offset"] == 3
    assert len(result["content"]) == len(before[2]["message"]["content"][0]["content"])
    assert len(call["input"]["command"]) == len(before[1]["message"]["content"][0]["input"]["command"])
    chunks = []
    for raws in (_raw(before), lines):
        chunk = telemetry._Chunk(b"k" * 16, "p", None)
        for raw in raws:
            chunk.add(raw)
        chunks.append(chunk)
    old, new = chunks
    assert [r[5:] for r in new.requests] == [r[5:] for r in old.requests]  # model, effort, tokens
    assert [r[7] for r in new.tools] == [r[7] for r in old.tools] == ["pytest", None, None]
    assert [r[:2] for r in new.results] == [r[:2] for r in old.results]
    assert new.results[0][0] == 15 * 50
    gap = new.requests[0][4] - telemetry._time(after[0]["timestamp"])
    assert gap == 60.5


def _one(line):
    lines, dropped = sanitize.sanitize(_raw([line]))
    return json.loads(lines[0]) if lines else dropped


@pytest.mark.parametrize("data", [
    {"limit": 33612345678}, {"offset": 48.8566}, {"version": "192.168.1.20"}, {"model": "claude-opus-4-19800512"}, {"timestamp": "2026-12-01"},
    {"input_tokens": 33612345678}, {"message": {"model": "claude-opus-4-1", "usage": {"input_tokens": 33612345678}}}, {"type": "text", "durationMs": 336123},
])
@pytest.mark.parametrize("place", ["input", "toolUseResult", "unknown"])
def test_a_known_key_inside_free_data_is_not_trusted(data, place):
    block = {"type": "tool_use", "name": "mcp__a__b", "input": data}
    line = {"type": "assistant", "message": {"content": [block]}} if place == "input" else {"type": "user", place: data}
    text = json.dumps(_one(line))
    assert [v for v in ("336123", "48.8566", "192.168", "19800512", "opus", "2026-12-01") if v in text] == []


@pytest.mark.parametrize("block", [
    {"type": "tool_use", "name": "line", "input": {"version": "192.168.1.20", "durationMs": 336123}},
    {"type": "tool_use", "name": "usage", "input": {"input_tokens": 336123}},
    {"type": "tool_use", "name": ["Read"], "input": {"limit": 336123}},
    {"type": "tool_result", "content": [{"type": "text", "usage": {"input_tokens": 336123}, "message": {"model": "claude-opus-5-6"}}]},
])
def test_a_tool_name_or_a_result_is_not_taken_for_the_structure(block):
    text = json.dumps(_one({"type": "assistant", "message": {"content": [block]}}))
    assert not [v for v in ("192.168", "336123", "opus") if v in text]


@pytest.mark.parametrize("command", ["pytest", "ls", "git status", "git status -s", "npm run lint"])
def test_a_command_keeps_its_family(command):
    line = _one({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}]}})
    kept = line["message"]["content"][0]["input"]["command"]
    assert len(kept) == len(command) and commands.family(kept) == commands.family(command)


def test_short_keys_stay_distinct():
    assert len(_one({"toolUseResult": dict.fromkeys("abcdefghijklmnop", 1)})["toolUseResult"]) == 16


def test_an_odd_line_does_not_stop_the_others():
    assert len(_one({"timestamp": "1960-01-01"})["timestamp"]) > 0
    deep = b'{"a":' * 900 + b"1" + b"}" * 900
    lines, dropped = sanitize.sanitize([deep, b'{"type": "user"}\n'])
    assert (len(lines), dropped) in ((1, 1), (2, 0)) and json.loads(lines[-1]) == {"type": "user"}


def test_two_runs_do_not_give_the_same_hashes():
    one, two = (sanitize.sanitize(_raw(_trace()))[0] for _ in range(2))
    assert one != two


def test_the_sanitizer_never_replaces_a_file(tmp_path):
    source, out = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    source.write_bytes(b"".join(_raw(_trace())))
    assert sanitize.main([str(source), str(out)]) == 0
    before = out.read_bytes()
    with pytest.raises(SystemExit):
        sanitize.main([str(source), str(out)])
    assert out.read_bytes() == before
