# -*- coding: utf-8 -*-
"""Tests for crewlib/telemetry.py: hand-written transcripts, a real database, no real conversation."""
import json
import os
import pathlib
import re
import subprocess
import sys
import time

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
from crewlib import commands, store, telemetry  # noqa: E402
from test_crewlib_store import _cost  # noqa: E402

T0 = 1_796_000_000  # 2026-11-30


def _at(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(T0 + seconds)) + ".000Z"


def _encode(path):
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


class Project:
    def __init__(self, base, root):
        self.base, self.root = base, root

    def folder(self, cwd=None):
        path = self.base / "projects" / _encode(cwd or self.root)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def write(self, name, lines, cwd=None, mode="w"):
        path = self.folder(cwd) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open(mode, encoding="utf-8", newline="\n") as fh:
            fh.writelines(json.dumps(line) + "\n" for line in lines)
        return path

    def line(self, kind, at, session="s1", **more):
        return {"type": kind, "timestamp": _at(at), "sessionId": session, "cwd": str(self.root), "version": "2.1.356",
                "uuid": f"{session}-{kind}-{at}", **more}

    def answer(self, mid, at, usage=(10, 20, 300, 40), blocks=(), model="claude-opus-5-6", session="s1", split=(40, 0), **more):
        tokens = dict(zip(("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"), usage))
        tokens["cache_creation"] = {"ephemeral_1h_input_tokens": split[0], "ephemeral_5m_input_tokens": split[1]}
        return self.line("assistant", at, session, effort="high",
                         message={"id": mid, "role": "assistant", "model": model, "content": list(blocks), "usage": tokens}, **more)

    def result(self, tool_id, at, content="ok", error=None, session="s1"):
        block = {"type": "tool_result", "tool_use_id": tool_id, "content": content}
        if error is not None:
            block["is_error"] = error
        return self.line("user", at, session, message={"role": "user", "content": [block]})


def _call(tool_id, name, **data):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": data}


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "mon projét"
    (root / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    monkeypatch.setattr(store.crewlib, "main_root", lambda: root)
    monkeypatch.setattr(telemetry, "_enabled", lambda: True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    return Project(tmp_path / "config", root)


def _import(*args):
    return telemetry.cli(["import", *args])


def _summary(*args):
    out = telemetry.cli(["summary", *args])
    assert out["ok"], out
    return out


def _rows(sql):
    with store.open(telemetry.tables) as st:
        return st.read(sql)


# --- totals -----------------------------------------------------------------

def test_repeated_usage_lines_and_a_forked_session_count_once(project):
    first = [project.answer("m1", 1), project.answer("m1", 2), project.answer("m1", 3),
             project.answer("m2", 4, (1, 2, 3, 4), split=(1, 3))]
    project.write("s1.jsonl", first)
    project.write("s2.jsonl", [{**line, "sessionId": "s2"} for line in first] + [project.answer("m3", 9, (5, 5, 5, 5), session="s2", split=(5, 0))])
    out = _import()
    assert out["ok"] and out["added"]["requests"] == 3
    got = _summary()
    assert got["requests"] == 3
    assert got["tokens"] == {"input": 16, "output": 27, "cache_read": 308, "cache_write": 49,
                             "cache_write_1h": 46, "cache_write_5m": 3}


def test_usage_that_grows_while_streaming_keeps_the_final_value(project):
    project.write("s1.jsonl", [project.answer("m1", 1, (10, 1, 300, 40)), project.answer("m1", 2, (10, 90, 300, 40))])
    _import()
    assert _summary()["tokens"]["output"] == 90


def test_second_import_adds_nothing(project):
    project.write("s1.jsonl", [project.answer("m1", 1, blocks=[_call("t1", "Bash", command="git status")]), project.result("t1", 2),
                               project.line("system", 3, subtype="turn_duration", durationMs=5)])
    assert _import()["added"] == {"requests": 1, "tools": 1, "events": 1}
    again = _import()
    assert again["added"] == {"requests": 0, "tools": 0, "events": 0}
    assert again["files"]["read"] == 0


def test_synthetic_messages_are_not_requests(project):
    project.write("s1.jsonl", [project.answer("m1", 1), project.answer("x", 2, (0, 0, 0, 0), model="<synthetic>")])
    _import()
    assert _summary()["requests"] == 1


def test_subagents_are_counted_with_their_type(project):
    project.write("s1.jsonl", [project.answer("m1", 1)])
    project.write("s1/subagents/agent-a1.jsonl", [project.answer("m2", 2, (1, 1, 1, 1), agentId="a1", isSidechain=True)])
    (project.folder() / "s1/subagents/agent-a1.meta.json").write_text('{"agentType": "crew-mates:reviewer"}', encoding="utf-8")
    _import()
    agents = _summary()["by_agent"]
    assert agents["main"]["requests"] == 1 and agents["crew-mates:reviewer"]["output"] == 1


def test_an_agent_type_known_later_is_filled_in(project):
    name = "s1/subagents/agent-a1.jsonl"
    project.write(name, [project.answer("m1", 1, agentId="a1")])
    _import()
    assert list(_summary()["by_agent"]) == ["unknown agent"]
    (project.folder() / "s1/subagents/agent-a1.meta.json").write_text('{"agentType": "Explore"}', encoding="utf-8")
    _import()
    assert list(_summary()["by_agent"]) == ["Explore"]


@pytest.mark.parametrize("order", [("s1", "s2"), ("s2", "s1")])
@pytest.mark.parametrize("mark", ["derived-from", "forkedFrom"])
def test_messages_shared_with_a_fork_belong_to_the_original_session(project, order, mark):
    shared = [project.answer("m1", 1), project.line("system", 2, subtype="turn_duration", durationMs=5)]
    copy = [{**line, "sessionId": "s2", **({"forkedFrom": {"sessionId": "s1"}} if mark == "forkedFrom" else {})} for line in shared]
    head = [{"type": "derived-from", "sessionId": "s2", "sessions": [{"type": "x", "id": "s1", "via": "fork"}]}] if mark == "derived-from" else []
    files = {"s1": shared + [project.answer("m3", 9)], "s2": head + copy + [project.answer("m2", 5, session="s2")]}
    for n, name in enumerate(order):
        path = project.write(f"{name}.jsonl", files[name])
        os.utime(path, (T0 + n, T0 + n))
    _import()
    assert [(_summary("--session", s)["requests"], _summary("--session", s)["turns"]) for s in ("s1", "s2")] == [(2, 1), (1, None)]


@pytest.mark.parametrize("parents", [
    {n: [n - 1] for n in range(1, 2000)}, {n: range(n) for n in range(1, 50)}, {0: [1], 1: [0]},
], ids=["long chain", "all ancestors", "cycle"])
def test_any_session_lineage_is_ordered_quickly(parents):
    sessions = sorted({*parents, 0}, reverse=True)
    start = time.perf_counter()
    rank = telemetry._originals_first(sessions, parents)
    assert time.perf_counter() - start < 1 and sorted(rank) == sorted(sessions)
    if parents.get(0) is None:
        assert sorted(rank, key=rank.get) == sorted(sessions)


# --- incremental ------------------------------------------------------------

def test_an_incomplete_last_line_waits_for_the_next_import(project):
    path = project.write("s1.jsonl", [project.answer("m1", 1)])
    text = json.dumps(project.answer("m2", 2)).encode()
    with path.open("ab") as fh:
        fh.write(text[:50])
    assert _import()["added"]["requests"] == 1
    with path.open("ab") as fh:
        fh.write(text[50:] + b"\n")
    assert _import()["added"]["requests"] == 1
    assert _summary()["requests"] == 2


def test_a_result_that_arrives_in_a_later_import_completes_its_call(project):
    project.write("s1.jsonl", [project.answer("m1", 1, blocks=[_call("t1", "Bash", command="ls")])])
    _import()
    project.write("s1.jsonl", [project.result("t1", 2, "abcde", True)], mode="a")
    _import()
    assert _rows("SELECT output_chars, error FROM telemetry_tool") == [(5, 1)]


@pytest.mark.parametrize("ids", [["n1"], ["n1", "n2", "n3"]], ids=["shrank", "grew"])
def test_a_replaced_file_is_read_again_and_old_rows_stay(project, ids):
    project.write("s1.jsonl", [project.answer("m1", 1), project.answer("m2", 2)])
    _import()
    project.write("s1.jsonl", [project.answer(mid, 10 + n) for n, mid in enumerate(ids)])
    assert _import()["added"]["requests"] == len(ids)
    assert _summary()["requests"] == 2 + len(ids)


def test_purged_transcripts_keep_their_rows(project):
    path = project.write("s1.jsonl", [project.answer("m1", 1)])
    _import()
    path.unlink()
    assert _import()["ok"] and _summary()["requests"] == 1


# --- tool calls -------------------------------------------------------------

def test_tool_calls_keep_sizes_families_and_comparable_hashes(project):
    calls = [_call("t1", "Bash", command="cd /x && FOO=1 git  status", description="a"),
             _call("t2", "Bash", command="cd /x && FOO=1 git status", description="b"),
             _call("t3", "Bash", command="python -m pytest crew -q"), _call("t4", "Bash", command="my-private-script --go"),
             _call("t5", "Read", file_path="/x/a.py", offset=5, limit=10), _call("t6", "Read", file_path="/x/a.py")]
    image = [{"type": "text", "text": "abc"}, {"type": "image", "source": {"data": "zzzz"}}]
    project.write("s1.jsonl", [project.answer("m1", 1, blocks=calls), project.result("t1", 2, "x" * 7), project.result("t5", 3, image)])
    _import()
    rows = {r[0]: r[1:] for r in _rows("SELECT id, family, output_chars, error, input_hash, target_hash, range_start, range_limit FROM telemetry_tool")}
    assert [rows[f"t{n}"][0] for n in range(1, 7)] == ["git status", "git status", "pytest", "other", None, None]
    assert rows["t1"][1:3] == (7, 0) and rows["t2"][1:3] == (None, None) and rows["t5"][1] == 3
    assert rows["t1"][3] == rows["t2"][3] != rows["t3"][3]
    assert rows["t5"][4] == rows["t6"][4] is not None and rows["t5"][5:] == (5, 10)
    got = _summary()["tools"]
    assert got["Bash"]["calls"] == 4 and got["Bash"]["families"]["git status"]["calls"] == 2


def test_hashes_differ_from_one_store_to_another(project):
    project.write("s1.jsonl", [project.answer("m1", 1, blocks=[_call("t1", "Bash", command="ls")])])
    seen = set()
    for _ in range(2):
        _import()
        seen.add(_rows("SELECT input_hash FROM telemetry_tool")[0][0])
        store.purge(store.local_dir(), yes=True)
    assert len(seen) == 2


def test_no_text_reaches_the_database(project):
    secrets = ["PLANTprompt", "PLANTcommand", "PLANToutput", "PLANTpath", "PLANTanswer"]
    project.write("s1.jsonl", [
        project.line("user", 0, message={"role": "user", "content": secrets[0]}),
        project.answer("m1", 1, blocks=[{"type": "text", "text": secrets[4]}, _call("t1", "Bash", command=f"{secrets[1]} --x"),
                                        _call("t2", "Read", file_path=f"/{secrets[3]}"), _call("t3", "Bash", command=f"git {secrets[1]}")]),
        project.result("t1", 2, secrets[2]), project.result("t2", 3, secrets[2], True),
        project.line("system", 4, subtype="compact_boundary", content=secrets[0])])
    _import()
    data = b"".join(p.read_bytes() for p in store.local_dir().iterdir())
    assert b"claude-opus-5-6" in data
    assert _encode(project.root.name).encode() not in data and project.root.name.encode() not in data
    assert [s for s in secrets if s.encode() in data] == []


# --- events -----------------------------------------------------------------

def test_turns_active_time_and_compactions(project):
    lines = [project.answer("m1", 1), project.line("system", 2, subtype="turn_duration", durationMs=1500),
             project.line("system", 3, subtype="turn_duration", durationMs=500), project.line("system", 4, subtype="compact_boundary")]
    project.write("s1.jsonl", lines)
    project.write("s2.jsonl", [{**line, "sessionId": "s2", "uuid": f"other{n}"} for n, line in enumerate(lines)])
    _import()
    got = _summary()
    assert (got["turns"], got["active_ms"]) == (2, 2000)
    assert got["compactions"] == {"count": 1, "tokens": "unknown"}


# --- format guard -----------------------------------------------------------

def _broken(line):
    line["message"]["usage"] = {"tokens": 3}
    return line


def test_an_altered_format_is_unavailable_and_not_an_error(project):
    project.write("s1.jsonl", [project.answer(f"m{n}", n) for n in range(10)] + [{**_broken(project.answer("b", 50)), "version": "9.9.9"}])
    out = _import()
    assert out["ok"] and out["added"]["requests"] == 0
    assert out["unavailable"] == [{"file": "s1.jsonl", "version": "9.9.9"}]
    got = _summary()
    assert got["state"] == "unavailable" and got["tokens"] is None and got["unavailable"] == out["unavailable"]


def test_a_few_unreadable_lines_are_tolerated_and_reported(project):
    project.write("s1.jsonl", [project.answer(f"m{n}", n) for n in range(30)] + [_broken(project.answer("b", 50))])
    assert _import()["unavailable"] == []
    got = _summary()
    assert (got["state"], got["requests"], got["skipped_lines"]) == ("ok", 30, 1)


def test_tool_results_without_any_assistant_line_are_unavailable(project):
    project.write("s1.jsonl", [project.result("t1", 1)])
    assert len(_import()["unavailable"]) == 1


def test_lines_of_odd_shapes_never_raise(project):
    path = project.write("s1.jsonl", [project.answer(f"m{n}", n) for n in range(60)] + [
        [], 3, {"type": "derived-from", "sessions": 5}, {"type": "derived-from", "sessions": [7, {"id": []}]}, {"type": "assistant"}, {"type": "user", "message": "tool_result"}, {"type": "user", "message": {"content": [3, {"type": "tool_result"}]}},
        {"type": "system", "subtype": "turn_duration", "durationMs": "x"}])
    path.write_bytes(b'{"type": "derived-from", "sessions": 5}\n' + path.read_bytes())
    with path.open("ab") as fh:
        fh.write(b'{"type":"assistant", broken\n\xff\xfe\n')
    assert _import()["ok"] and _summary()["requests"] == 60


# --- scope ------------------------------------------------------------------

def test_worktrees_are_grouped_and_other_projects_left_out(project, tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=project.root, check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=60)

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "c")
    elsewhere, removed = tmp_path / "elsewhere", tmp_path / f"{project.root.name}-batch-gone"
    git("worktree", "add", "-q", str(elsewhere), "-b", "w")
    neighbour = tmp_path / f"{project.root.name}-other"
    for n, cwd in enumerate([project.root, elsewhere, removed, project.root / "crew", neighbour, tmp_path / "unrelated"]):
        project.write(f"s{n}.jsonl", [{**project.answer(f"m{n}", n, session=f"s{n}"), "cwd": str(cwd)}], cwd=cwd)
    _import()
    assert sorted(_rows("SELECT id FROM telemetry_request")) == [("m0",), ("m1",), ("m2",), ("m3",)]
    neighbour.mkdir()
    _import("--project", str(neighbour))
    assert _summary()["requests"] == 4 and _summary("--project", str(neighbour))["requests"] == 1


def test_the_folder_of_a_given_transcript_is_used(project, tmp_path):
    path = project.write(tmp_path / "custom" / "s1.jsonl", [project.answer("m1", 1)])
    assert _import("--transcript", str(path))["added"]["requests"] == 1


def test_a_transcript_of_another_project_is_refused(project, tmp_path):
    path = project.write(tmp_path / "custom" / "s1.jsonl", [project.answer("m1", 1, cwd=str(tmp_path / "foreign"))])
    out = _import("--transcript", str(path))
    assert out["ok"] is False and "--project" in out["error"]
    assert _import("--transcript", str(path.with_name("typo.jsonl")))["ok"] is False
    assert _summary()["state"] == "empty"


def test_a_repository_nested_in_the_project_is_left_out(project):
    nested, inside = project.root / "vendor" / "other", project.root / "src"
    (project.root / ".git").mkdir()
    (nested / ".git").mkdir(parents=True)
    for n, cwd in enumerate([nested, inside]):
        project.write(f"s{n}.jsonl", [{**project.answer(f"m{n}", n, session=f"s{n}"), "cwd": str(cwd)}], cwd=cwd)
    _import()
    assert _rows("SELECT id FROM telemetry_request") == [("m1",)]


def test_two_projects_sharing_a_folder_name_are_told_apart(project):
    twin = project.root.with_name(project.root.name.replace(" ", "_"))
    assert _encode(twin) == _encode(project.root)
    project.write("s1.jsonl", [project.answer("m1", 1)])
    project.write("s2.jsonl", [project.answer("m2", 2, session="s2", cwd=str(twin))])
    _import()
    assert _rows("SELECT id FROM telemetry_request") == [("m1",)]
    _import("--project", str(twin))
    assert _summary()["requests"] == _summary("--project", str(twin))["requests"] == 1


def test_a_given_subagent_transcript_stays_a_subagent(project, tmp_path):
    path = project.write(tmp_path / "custom" / "s1" / "subagents" / "agent-a1.jsonl", [project.answer("m2", 1, agentId="a1")])
    project.write(tmp_path / "custom" / "s1.jsonl", [project.answer("m1", 1)])
    _import("--transcript", str(path))
    assert _rows("SELECT id, agent FROM telemetry_request ORDER BY id") == [("m1", None), ("m2", "a1")]


def test_figures_missing_from_the_transcript_are_not_zero(project):
    bare = project.answer("m2", 2, blocks=[_call("t1", "Read", file_path="/a.png")])
    del bare["message"]["usage"]["cache_creation"]
    project.write("s1.jsonl", [project.answer("m1", 1), bare, project.result("t1", 3, [{"type": "image", "source": {}}])])
    _import()
    got = _summary()
    assert got["tokens"]["cache_write"] == 80 and got["tokens"]["cache_write_1h"] is None
    assert (got["turns"], got["active_ms"]) == (None, None)
    assert got["tools"]["Read"]["unknown_size"] == 1


def test_summary_filters(project):
    project.write("s1.jsonl", [project.answer("m1", 0), project.answer("m2", 5 * 86400)])
    project.write("s2.jsonl", [project.answer("m3", 5 * 86400, session="s2")])
    _import()
    day = time.strftime("%Y-%m-%d", time.gmtime(T0 + 3 * 86400))
    assert [_summary(*a)["requests"] for a in ([], ["--since", day], ["--session", "s1"], ["--since", day, "--session", "s1"])] == [3, 2, 2, 1]
    assert telemetry.cli(["summary", "--since", "nonsense"])["ok"] is False


def test_nothing_imported_is_not_zero(project):
    got = _summary()
    assert got["state"] == "empty" and got["tokens"] is None


def test_telemetry_off_reads_and_writes_nothing(project, monkeypatch):
    project.write("s1.jsonl", [project.answer("m1", 1)])
    monkeypatch.setattr(telemetry, "_enabled", lambda: False)
    assert _import() == {"ok": True, "state": "off"} == telemetry.cli(["summary"])
    assert not store.local_dir().exists()


@pytest.mark.parametrize("folder", ["root", "main"])
@pytest.mark.parametrize("value, expected", [(None, True), ("on", True), ("off", False), ("OFF", False), ("false", False),
                                             ("off  # privacy", False), ("disabled", False), ("on # yes", True)])
def test_the_setting_is_read_from_the_project_config(tmp_path, monkeypatch, folder, value, expected):
    """From the main checkout too: a worktree does not have a file that is not committed."""
    for name in ("root", "main"):
        (tmp_path / name / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    monkeypatch.setattr(telemetry.crewlib, "project_root", lambda: tmp_path / "root")
    monkeypatch.setattr(telemetry.crewlib, "main_root", lambda: tmp_path / "main")
    if value is not None:
        (tmp_path / folder / "crew" / "CLAUDE_CONTEXT" / "CREW_CONFIG.md").write_text(f"telemetry : {value}\n", encoding="utf-8")
    assert telemetry._enabled() is expected


def test_an_unusable_store_is_reported(project):
    project.write("s1.jsonl", [project.answer("m1", 1)])
    store.local_dir().write_text("a file, not a folder")
    out = _import()
    assert out["ok"] is False and out["error"]


@pytest.mark.parametrize("command, family", [
    ("git status; python -m pytest -q | tail -3", "pytest"), ("cat a && npm run lint:fix", "npm lint"), ("npm run dev", "npm run"),
    ("git log | head", "git log"), ("grep -n 'a|pytest' b", "grep"), ('git commit -m "x; pytest y"', "git commit"),
    ("cat <<'EOF' > a\npytest\nEOF\ngit add a", "cat"), ("cat <<EOF > a\nx\nEOF\npytest a", "pytest"),
    ('"C:/tools/git.exe" status', "git status"), ("", "other"),
    ("timeout 110 python -m pytest -q", "pytest"), ("timeout -k 5 2m pytest", "pytest"), ("(cd a && pytest)", "pytest"),
    ("uv run pytest", "pytest"), ("poetry run ruff check .", "ruff"), ("cat a; if pytest; then echo ok; fi", "pytest"),
    ("git status; python scripts/test_x.py", "python"), ("cat a; ./private-tool", "other"), ("git status \\\n  --short", "git status"),
    ("for f in a b; do cat $f; done", "cat"), ("X=$(git status); echo $X", "git status"), ("x" * 20_000, "other")])
def test_a_command_is_filed_under_the_check_it_runs_or_may_run(command, family):
    assert commands.family(command) == family


def test_calls_imported_by_an_older_format_get_their_new_family(project, monkeypatch):
    project.write("s1.jsonl", _shell(project, ("Bash", {"command": "git status; pytest"}, "x")))
    with monkeypatch.context() as older:
        older.setattr(telemetry, "FORMAT", telemetry.FORMAT - 1)
        older.setattr(commands, "read", lambda command, cwd: commands.Reading("git status", commands.READS, None, ""))
        _import()
    assert _import()["added"]["tools"] == 0
    assert _rows("SELECT family, output_chars FROM telemetry_tool") == [("pytest", 1)]


# --- snapshot ---------------------------------------------------------------

def _snapshot(path, *args):
    out = telemetry.cli(["snapshot", "--out", str(path), *args])
    assert out["ok"], out
    return json.loads(path.read_text(encoding="utf-8"))


def _shell(project, *calls, session="s1"):
    """Lines of tool calls made one after the other: (tool, input, output)."""
    lines = []
    for n, (tool, data, output) in enumerate(calls):
        tool_id = f"{session}-t{n}"
        lines += [project.answer(f"{session}-m{n}", 10 * n, blocks=[_call(tool_id, tool, **data)], session=session),
                  project.result(tool_id, 10 * n + 1, output, session=session)]
    return lines


def test_two_snapshots_differ_only_by_their_date(project, tmp_path, monkeypatch):
    project.write("s1.jsonl", _shell(project, ("Bash", {"command": "pytest"}, "x" * 30)))
    first = _snapshot(tmp_path / "a.json")
    monkeypatch.setattr(telemetry.time, "time", lambda: T0 + 10 ** 7)
    second = _snapshot(tmp_path / "b.json")
    assert first.pop("created_at") != second.pop("created_at")
    assert first == second


def test_a_snapshot_never_replaces_a_file(project, tmp_path):
    project.write("s1.jsonl", [project.answer("m1", 1)])
    path = tmp_path / "a.json"
    path.write_text("precious")
    out = telemetry.cli(["snapshot", "--out", str(path)])
    assert out["ok"] is False and "exists" in out["error"]
    assert path.read_text() == "precious"


def test_a_snapshot_says_when_there_is_too_little_data(project, tmp_path):
    for n in range(10):
        project.write(f"s{n}.jsonl", [project.answer(f"m{n}", n, session=f"s{n}")])
    day = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(T0 + 9))
    assert _snapshot(tmp_path / "a.json")["enough_data"] is True
    got = _snapshot(tmp_path / "b.json", "--until", day)  # the end of the period is excluded
    assert got["enough_data"] is False and got["samples"]["sessions"] == 9


def test_an_empty_snapshot_has_no_zero_in_place_of_unknown_figures(project, tmp_path):
    got = _snapshot(tmp_path / "a.json")
    assert got["enough_data"] is False
    assert got["figures"]["context_per_request"] == {"value": None, "n": 0, "kind": "unavailable"}
    assert got["figures"]["closures"]["kind"] == "unavailable"


def test_a_snapshot_holds_no_private_text(project, tmp_path):
    private = ["acme", "PLANT", project.root.name, _encode(project.root), str(tmp_path)]
    project.write("s1.jsonl", [
        *_shell(project, ("Bash", {"command": "acme-deploy PLANT"}, "PLANT"), ("Read", {"file_path": "/PLANT"}, "PLANT"),
                ("mcp__acme__search", {"q": "PLANT"}, "PLANT"), ("AcmeTool", {}, "PLANT")),
        project.answer("m9", 90, model="acme/model")])
    project.write("s1/subagents/agent-a1.jsonl", [project.answer("m10", 95, agentId="a1", isSidechain=True)])
    (project.folder() / "s1/subagents/agent-a1.meta.json").write_text('{"agentType": "acme-reviewer"}', encoding="utf-8")
    path = tmp_path / "a.json"
    got = _snapshot(path)
    text = path.read_text(encoding="utf-8")
    assert [p for p in private if p.lower() in text.lower()] == []
    assert got["tool_output"]["main"]["by_tool"]["mcp"]["calls"] == 1
    assert got["tool_output"]["main"]["by_tool"]["other"]["calls"] == 1
    assert got["versions"]["claude_code"] == ["2.1.356"]


def test_snapshot_context_figures(project, tmp_path):
    project.write("s1.jsonl", [project.answer("m1", 1, (0, 1, 50_000, 0)), project.answer("m2", 2, (0, 1, 150_000, 0)),
                               project.answer("m3", 3, (1, 1, 150_000, 0))])
    project.write("s2.jsonl", [project.answer("m4", 4, (0, 1, 70_000, 0), session="s2")])
    got = _snapshot(tmp_path / "a.json")["figures"]
    assert got["requests_above_150k_share"] == {"value": 0.25, "n": 4, "kind": "measured"}
    assert got["input_above_150k_share"]["value"] == round(150_001 / 420_001, 4)
    assert got["sessions_above_150k"] == {"value": 1, "n": 2, "kind": "measured"}
    assert got["first_request_context_median"]["value"] == 60_000


def test_snapshot_share_of_test_output(project, tmp_path):
    project.write("s1.jsonl", _shell(
        project, ("Bash", {"command": "cd x && python -m pytest -q"}, "x" * 20), ("Bash", {"command": "npx eslint ."}, "x" * 10),
        ("Bash", {"command": "cat a; python check.py"}, "x" * 30), ("Bash", {"command": "git log"}, "x" * 20), ("Read", {"file_path": "a"}, "x" * 20)))
    got = _snapshot(tmp_path / "a.json")
    assert got["figures"]["check_output_share_main"] == {"value": 0.3, "n": 5, "kind": "heuristic"}
    assert got["figures"]["check_output_share_of_shell_main"]["value"] == round(30 / 80, 4)
    assert got["figures"]["check_output_share_ceiling_main"]["value"] == 0.6  # with what may hide a test run
    assert got["tool_output"]["main"]["shell_families"]["git"] == {"calls": 1, "chars": 20}


def test_snapshot_repeated_commands(project, tmp_path):
    status = ("Bash", {"command": "git status"}, "ok")
    edit = ("Edit", {"file_path": "a", "old_string": "1", "new_string": "2"}, "ok")
    project.write("s1.jsonl", _shell(project, status, status, edit, status, ("Bash", {"command": "git log"}, "ok")))
    project.write("s2.jsonl", _shell(project, status, session="s2"))
    got = _snapshot(tmp_path / "a.json")["figures"]
    assert got["repeated_commands_main"] == {"value": 2, "n": 5, "kind": "measured"}
    assert got["repeated_commands_without_edit_main"] == {"value": 1, "n": 5, "kind": "heuristic"}


@pytest.mark.parametrize("second, exact, overlapping", [
    ({"offset": 1, "limit": 10}, 1, 0), ({"offset": 10, "limit": 10}, 0, 1), ({"offset": 11, "limit": 10}, 0, 0), ({}, 0, 1)])
def test_snapshot_repeated_reads(project, tmp_path, second, exact, overlapping):
    read = ("Read", {"file_path": "a", "offset": 1, "limit": 10}, "text")
    project.write("s1.jsonl", _shell(project, read, ("Read", {"file_path": "a", **second}, "text"), ("Read", {"file_path": "b"}, "text")))
    got = _snapshot(tmp_path / "a.json")["figures"]
    assert (got["repeated_reads_main"]["value"], got["overlapping_reads_main"]["value"]) == (exact, overlapping)
    assert got["repeated_reads_main"]["n"] == 3


def test_a_read_after_an_edit_of_the_file_is_not_a_repeat(project, tmp_path):
    read = ("Read", {"file_path": "a"}, "text")
    edit = ("Edit", {"file_path": "a", "old_string": "1", "new_string": "2"}, "ok")
    project.write("s1.jsonl", _shell(project, read, edit, read))
    got = _snapshot(tmp_path / "a.json")["figures"]
    assert (got["repeated_reads_main"]["value"], got["overlapping_reads_main"]["value"]) == (0, 0)


def test_every_persona_has_its_name_in_a_snapshot():
    personas = {path.stem for path in (CREW.parent / ".claude" / "agents").glob("*.md")}
    assert personas and personas <= telemetry._KNOWN_AGENTS


def test_a_history_is_read_in_both_orders(project):
    (project.root / "crew" / "CLAUDE_CONTEXT" / "HISTORY.md").write_text(
        "# H\n## 2026-01-03\na day without a task\n## 2026-01-02 — b (batch « x »)\nReview: b\n## a — 2026-01-01\nReview: a\n## c — 01/01\nno year\n", encoding="utf-8")
    assert telemetry.history(project.root) == [("b", "2026-01-02", "\nReview: b\n"), ("a", "2026-01-01", "\nReview: a\n")]


def test_a_history_without_closure_in_the_period_is_a_zero(project, tmp_path):
    project.write("s1.jsonl", [project.answer("m1", 0)])
    (project.root / "crew" / "CLAUDE_CONTEXT" / "HISTORY.md").write_text("# H\n## a — 2020-01-01\n", encoding="utf-8")
    got = _snapshot(tmp_path / "a.json", "--since", "2026-01-01")["figures"]
    assert got["closures"] == {"value": 0, "n": 0, "kind": "measured"}
    assert got["reviewer_runs_per_closure"]["kind"] == "unavailable"


def test_a_snapshot_counts_the_transcripts_it_could_not_open(project, tmp_path, monkeypatch):
    project.write("s1.jsonl", [project.answer("m1", 1)])
    project.write("s2.jsonl", [project.answer("m2", 2, session="s2")])
    read = telemetry._read_new

    def locked(path, *args):
        if path.name == "s2.jsonl":
            raise PermissionError
        return read(path, *args)

    monkeypatch.setattr(telemetry, "_read_new", locked)
    assert _snapshot(tmp_path / "a.json")["samples"]["unreadable_transcripts"] == 1


def test_snapshot_reviewer_runs_per_closure(project, tmp_path):
    day = 86400
    project.write("s1.jsonl", [project.answer("m1", 0)])
    for n, kind in enumerate(("reviewer", "crew-mates:reviewer", "reviewer", "Explore")):
        project.write(f"s1/subagents/agent-a{n}.jsonl", [project.answer(f"a{n}", 3 * day + n, agentId=f"a{n}", isSidechain=True)])
        (project.folder() / f"s1/subagents/agent-a{n}.meta.json").write_text(json.dumps({"agentType": kind}), encoding="utf-8")
    dates = [time.strftime("%Y-%m-%d", time.localtime(T0 + d * day)) for d in (1, 3, 4)]
    ctx = project.root / "crew" / "CLAUDE_CONTEXT"
    (ctx / "HISTORY.md").write_text(f"# H\n<!--\n## slug — {dates[1]}\n-->\n## b — {dates[1]}\ntext\n## c — {dates[2]}\n## no date\n", encoding="utf-8")
    (ctx / "HISTORY_ARCHIVE.md").write_text(f"## a — {dates[0]}\n", encoding="utf-8")
    got = _snapshot(tmp_path / "a.json")
    assert got["subagents"]["reviewer"]["runs"] == 3
    assert got["figures"]["closures"] == {"value": 3, "n": 3, "kind": "measured"}
    # The closure older than the first subagent transcript is left out
    assert got["figures"]["reviewer_runs_per_closure"] == {"value": 1.5, "n": 2, "kind": "heuristic"}
    assert got["period"]["first_subagent"] == dates[1] and got["period"]["first_main"] == time.strftime("%Y-%m-%d", time.localtime(T0))


def test_a_snapshot_in_a_wrong_period_or_with_telemetry_off_writes_nothing(project, tmp_path, monkeypatch):
    path = tmp_path / "a.json"
    assert telemetry.cli(["snapshot", "--out", str(path), "--until", "nonsense"])["ok"] is False
    monkeypatch.setattr(telemetry, "_enabled", lambda: False)
    assert telemetry.cli(["snapshot", "--out", str(path)]) == {"ok": True, "state": "off"}
    assert not path.exists()


# --- speed ------------------------------------------------------------------

def test_100_mb_import_and_empty_import_are_fast(project):
    chunk = []
    for n in range(1000):
        chunk.append(project.answer(f"m@{n}", n, blocks=[_call(f"t@{n}", "Bash", command="git status")]))
        chunk.append(project.result(f"t@{n}", n, "line of output\n" * 230))
    text = "".join(json.dumps(line) + "\n" for line in chunk)
    path, size, part = project.folder() / "s1.jsonl", 0, 0
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        while size < 100 * 1024 * 1024:
            size += fh.write(text.replace("@", f"{part}-"))
            part += 1

    def decode():
        with path.open("rb") as fh:
            for line in fh:
                json.loads(line)

    def first_import():
        for file in (project.root / "crew" / ".local").glob("crew.db*"):
            file.unlink()
        return _import()["added"]["requests"]
    added, cost = _cost(first_import, decode)
    assert added == 3 * [part * 1000]
    start = time.process_time()
    assert _import()["added"]["requests"] == 0
    again = time.process_time() - start
    # Same target in docs/v2/BASELINE_AND_BENCHMARK_PLAN.md. Measured: 3.1 to 4.4.
    assert cost < 9.3 and again < 1


# --- what the loop report needs ---------------------------------------------

READ, WRITES, MOVES = commands.READS, commands.WRITES, commands.MOVES


@pytest.mark.parametrize("command, expected", [
    ("git status", READ), ("cd src && python -m pytest -q 2>&1 | tail -5", READ), ("rg -n x src 2>/dev/null", READ), ("sleep 5; git log", READ),
    ("find . -name '*.py'", READ), ("sed -n 1,9p a.py", READ), ("npm run lint", READ), ("sed 's/i/j/' a", READ),
    ("pytest -q > /dev/null", READ), ("python ~/.claude/heavy.py python -m pytest", READ), ("grep 'a > b' x", READ),
    ("sed -i s/a/b/ a.py", WRITES), ("sed -Ei.bak s/a/b/ a.py", WRITES), ("ls &> a.txt", WRITES), ("echo x > a.txt", WRITES), ("cat > a.py <<'E'\nx\nE", WRITES), ("python fix.py", WRITES),
    ("npx eslint --fix src", WRITES), ("ruff format .", WRITES), ("find . -delete", WRITES), ("rm a; pytest", WRITES), ("./private-tool", WRITES),
    ("pytest -q > a.log 2>&1", READ), ("pytest | tee a.log", READ), ("make test", READ), ("make", READ), ("sort -u a", READ), ("grep -w a b", READ),
    ("npm test -- -u", WRITES), ("npx playwright test b -u", WRITES), ("cat a | tee b.py; pytest", WRITES), ("ruff --quiet format .", WRITES),
    ("npm run lint:fix", WRITES), ("npx prettier -w src", WRITES), ("npx jest -u", WRITES), ("make migrate", WRITES), ("gradle spotlessApply", WRITES),
    ("pytest > a.log; echo x > b.py", WRITES), ("git bisect good", MOVES), ("npx playwright install", MOVES),
    ("pytest --snapshot-update", WRITES), ("git commit -m x", WRITES), ("git branch new", WRITES),
    ("git checkout main", MOVES), ("git stash && pytest", MOVES), ("npm install", MOVES), ("pip install x", MOVES),
])
def test_whether_a_command_may_change_something(command, expected):
    assert commands.read(command).changes == expected


@pytest.mark.parametrize("command", [
    "pytest", "python -m pytest -q", "cd a && python -m pytest crew scripts/dev -q 2>&1 | tail -5", "npm test", "npm run test", "npx jest --ci",
    "go test ./...", "cargo test", "pytest a.py && pytest", "npx vitest run", "go test -timeout=60s ./...", "mvn clean test", "npm run test:unit",
    "pytest \"tests\"", "python ~/.claude/heavy.py python -m pytest -q", "python crew/crew_tools.py heavy run --name s -- python -m pytest",
])
def test_a_full_suite_is_recognized(command):
    assert commands.read(command, "/p").suite


@pytest.mark.parametrize("command", [
    "pytest tests/test_a.py", "pytest a.py::test_b", "pytest -k name", "pytest --lf", "pytest -m slow", "npx jest button", "npm test -- button",
    "go test ./pkg", "cargo test name", "cargo test --lib", "cargo test --test ui",
    "cargo test --no-run", "mvn test -Dtest=A", "gradle test --tests A", "grep pytest a", "npm run lint", "git status", "pytest --collect-only", "",
    'pytest "tests/test_a.py"', 'pytest "my tests/test_a.py"', "pytest -kname", "pytest --sw", "pytest --ignore=a", "npx vitest run button", "cargo test run", "npx vitest run --shard=1/2",
])
def test_a_targeted_run_is_not_a_full_suite(command):
    assert commands.read(command, "/p").suite is None


def test_the_same_suite_has_one_identity_whatever_its_output_options():
    same = {commands.read(c, "/p").suite for c in ("pytest", "python -m pytest -q", "pytest -x --tb=short | tail -20")}
    others = {commands.read("cd web && pytest", "/p").suite, commands.read("pytest crew", "/p").suite, commands.read("pytest", "/q").suite,
              commands.read("npm run test:unit", "/p").suite, commands.read("npm run test:e2e", "/p").suite}
    assert len(same) == 1 and len(same | others) == 6


def test_the_folder_of_a_command_follows_its_first_cd():
    same = {commands.read("cd /p/w && pytest", cwd).folder for cwd in ("/a", "/b")}
    assert len(same) == 1
    assert len({commands.read("cd w && pytest", cwd).folder for cwd in ("/a", "/b")}) == 2
    assert len({commands.read("cd /p/w && pytest", cwd).suite for cwd in ("/a", "/b")}) == 1


def test_a_compaction_copied_into_a_subagent_file_stays_with_the_main_conversation(project):
    line = project.line("system", 5, subtype="compact_boundary")
    for first, second in ((None, "a1"), ("a2", None)):
        for agent in (first, second):
            project.write(f"s1/subagents/agent-{agent}.jsonl" if agent else "s1.jsonl", [project.answer(f"m{agent}", 1), line])
            _import()
    assert _rows("SELECT agent FROM telemetry_event") == [(None,)]


def test_edits_and_commands_keep_what_the_loop_report_needs(project):
    project.write("s1.jsonl", [
        project.answer("m1", 1, blocks=[_call("t1", "Edit", file_path="a.py", old_string="SECRET", new_string="b"),
                                        _call("t2", "Edit", file_path="a.py", old_string="b", new_string="SECRET"),
                                        _call("t3", "Write", file_path="a.py", content="b"), _call("t4", "Bash", command="git status"),
                                        _call("t5", "Bash", command="git log"), _call("t6", "Bash", command="pytest")]),
        {**project.result("t4", 2), "toolUseResult": {"bashEditDiff": {"files": [], "changedFiles": ["a.py"]}}},
        {**project.result("t5", 2), "toolUseResult": {"bashEditDiff": {"files": [], "unavailable": True}}}])
    _import()
    rows = {r[0]: r[1:] for r in _rows("SELECT id, max(changes, coalesce(wrote, 0)), suite, before_hash, after_hash FROM telemetry_tool")}
    assert rows["t1"][2:] == rows["t2"][:1:-1] and None not in rows["t1"][2:]
    assert rows["t3"][2:] == (None, rows["t1"][3])
    assert (rows["t4"][0], rows["t5"][0], rows["t1"][0]) == (WRITES, READ, None)
    assert rows["t6"][1] and rows["t4"][1] is None
    assert "SECRET" not in str(rows)


def test_an_agent_is_asked_the_same_thing_whatever_the_description(project):
    blocks = [_call(f"t{n}", "Agent", prompt="p", subagent_type="Explore", description=f"d{n}") for n in range(2)]
    project.write("s1.jsonl", [project.answer("m1", 1, blocks=blocks)])
    _import()
    assert len(set(_rows("SELECT input_hash FROM telemetry_tool"))) == 1


def test_a_fork_cut_before_a_result_does_not_forget_it(project):
    call = project.answer("m1", 1, blocks=[_call("t1", "Bash", command="git status")])
    project.write("s1.jsonl", [call, {**project.result("t1", 2), "toolUseResult": {"bashEditDiff": {"changedFiles": ["a"]}}}])
    _import()
    project.write("s2.jsonl", [{**call, "sessionId": "s2"}])
    _import()
    assert _rows("SELECT changes, wrote FROM telemetry_tool") == [(READ, 1)]


def test_a_store_of_the_former_schema_is_completed(project, monkeypatch):
    project.write("s1.jsonl", [project.answer("m1", 1, blocks=[_call("t1", "Edit", file_path="a", old_string="x", new_string="y")])])
    former = telemetry.tables()
    with monkeypatch.context() as older:
        older.setattr(telemetry, "FORMAT", telemetry.FORMAT - 1)
        _import()
    with store.open(telemetry.tables) as st:
        assert st.write(lambda db: [db.execute(f"ALTER TABLE telemetry_tool DROP COLUMN {c}") for c in ("changes", "suite", "before_hash", "after_hash", "folder_hash", "wrote")]
                        and db.execute("ALTER TABLE telemetry_event DROP COLUMN agent") and db.execute("UPDATE store_module SET version = 1 WHERE name = 'telemetry'"))
    assert len(former.migrations) == 2
    assert _import()["ok"]
    assert None not in _rows("SELECT before_hash, after_hash FROM telemetry_tool")[0]


def test_a_snapshot_gives_the_share_of_the_loops(project, tmp_path):
    project.write("s1.jsonl", _shell(project, *[("Bash", {"command": "pytest"}, "ok")] * 3, ("Read", {"file_path": "a"}, "x")))
    figures = _snapshot(tmp_path / "a.json")["figures"]
    assert figures["loops_all"]["value"] == 1 and figures["loop_tokens_share_all"] == {"value": 0.5, "n": 4, "kind": "heuristic"}
