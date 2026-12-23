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
from crewlib import store, telemetry  # noqa: E402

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


@pytest.mark.parametrize("value, expected", [(None, True), ("on", True), ("off", False), ("OFF", False), ("false", False),
                                             ("off  # privacy", False), ("disabled", False), ("on # yes", True)])
def test_the_setting_is_read_from_the_project_config(monkeypatch, value, expected):
    class Hook:
        @staticmethod
        def _claims_config():
            return {} if value is None else {"telemetry": value}

    monkeypatch.setattr(telemetry.crewlib, "_hook", lambda: Hook)
    assert telemetry._enabled() is expected


def test_an_unusable_store_is_reported(project):
    project.write("s1.jsonl", [project.answer("m1", 1)])
    store.local_dir().write_text("a file, not a folder")
    out = _import()
    assert out["ok"] is False and out["error"]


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
    start = time.perf_counter()
    assert _import()["added"]["requests"] == part * 1000
    full = time.perf_counter() - start
    start = time.perf_counter()
    assert _import()["added"]["requests"] == 0
    again = time.perf_counter() - start
    print(f"{size / 1e6:.0f} MB: {full:.2f} s, then {again:.2f} s")
    assert full < 10 and again < 1
