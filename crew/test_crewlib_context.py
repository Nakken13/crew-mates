# -*- coding: utf-8 -*-
"""Tests for crewlib/context.py: the ranking on small invented repositories, the command on real ones."""
import json
import pathlib
import sys

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
import crew_tools  # noqa: E402
import crewlib  # noqa: E402
from crewlib import context, index  # noqa: E402
from crewlib.index import File, Symbol  # noqa: E402
from test_crewlib_index import empty_repo, project  # noqa: E402,F401 - fixtures
from test_crewlib_store import _commit, _git, _record_runs, _write  # noqa: E402


def _file(*symbols, imports=()):
    """Python file with these symbols, one every ten lines, importing these paths."""
    return File("python", None, [Symbol(s, "function", 10 * i, "()") for i, s in enumerate(symbols, 1)],
                [(p, p) for p in imports])


DOC = File(None, None, [], [])


def _paths(entries):
    return [e.path for e in entries]


def _entry(entries, path):
    return next(e for e in entries if e.path == path)


# --- seeds ------------------------------------------------------------------

def test_paths_of_the_task_and_of_its_zone_come_first():
    files = {"a.py": _file("one", imports=["c.py"]), "b.py": _file("two"), "c.py": _file("three"), "d.py": _file("four")}
    found = context.manifest("Zone : `b.py`\nLook at a.py:12.", files)
    assert _paths(found) == ["b.py", "a.py", "c.py"]
    assert _entry(found, "b.py").reasons == ["in Zone"]
    assert _entry(found, "a.py").reasons == ["named in the task"]
    assert [e.confidence for e in found] == ["high", "high", "medium"]


def test_a_partial_path_is_found_unless_it_fits_too_many_files():
    files = {"lib/store.py": _file("x"), **{f"p{i}/__init__.py": _file(f"f{i}") for i in range(5)}}
    found = context.manifest("Fix `store.py` and `__init__.py`", files)
    assert [(e.path, e.reasons, e.confidence) for e in found] == [("lib/store.py", ["matches store.py in the task"], "medium")]


def test_symbols_named_in_the_task():
    files = {"a.py": _file("open_door", "Box.get_key"), "b.py": _file("other")}
    found = context.manifest("Why does get_key() fail?", files)
    assert _paths(found) == ["a.py"]
    assert found[0].reasons == ["defines get_key"] and found[0].symbols == [("Box.get_key", 20)]


def test_test_functions_are_listed_only_when_named():
    files = {"test_a.py": _file("test_door_opens", "test_door_shuts", "door_maker")}
    found = context.manifest("Zone : `test_a.py`\nThe door: `test_door_shuts` fails", files)
    assert found[0].symbols == [("test_door_shuts", 20), ("door_maker", 30)]


def test_a_symbol_defined_everywhere_names_no_file():
    files = {f"m{i}.py": _file("cli_main", f"f{i}") for i in range(6)}
    assert not [e for e in context.manifest("Call `cli_main`", files) if "defines" in " ".join(e.reasons)]


def test_files_to_create_are_new_and_bring_their_agents_file():
    files = {"lib/AGENTS.md": DOC, "AGENTS.md": DOC}
    found = context.manifest("Zone : `lib/{one,two}.py`, `<path>`, `../out.py`", files)
    assert _paths(found) == ["lib/one.py", "lib/two.py", "lib/AGENTS.md"]
    assert found[0].new and not found[2].new


def test_a_whole_folder_gives_its_most_connected_files():
    files = {f"lib/m{i:02}.py": _file(f"f{i}", imports=["lib/z_hub.py"]) for i in range(30)}
    files["lib/z_hub.py"] = _file("hub")
    found = context.manifest("Zone : `lib/`", files)
    assert found[0].path == "lib/z_hub.py" and len(found) == context.FOLDER_FILES
    assert found[0].reasons == ["in Zone lib/, 30 links"]


def test_patterns():
    files = {p: _file("x") for p in ("src/a.ts", "src/deep/b.ts", "src/deep/[id]/c.ts")}
    def inside(pattern):
        return sorted(_paths(context.manifest(f"Zone : `{pattern}`", files)))
    assert inside("src/*.ts") == ["src/a.ts"] and inside("src/**/*.ts") == sorted(files)
    assert inside("src/*/") == ["src/deep/[id]/c.ts", "src/deep/b.ts"] == inside("deep*/") and inside("**/b.*") == ["src/deep/b.ts"]
    assert inside("*.ts") == sorted(files) and inside("src/deep/[id]/*") == ["src/deep/[id]/c.ts"]


@pytest.mark.parametrize("zone", [".", "./"])
def test_a_zone_on_the_whole_repository(zone):
    files = {"a.py": _file("x"), "lib/b.py": _file("y", imports=["a.py"])}
    assert _paths(context.manifest(f"Zone : `{zone}`", files)) == ["a.py", "lib/b.py"]


@pytest.mark.parametrize("odd", ["{a,b}" * 40, "{" * 3000 + "a" + "}" * 3000, "*a" * 40 + "b", "*a" * 7 + "b",
                                 "{" * 99 + "a" + ",b}" * 99, "{a}" * 3000])
def test_odd_texts_cost_nothing(odd):
    """Without a limit, these take minutes or raise."""
    files = {"a" * 200 + ".py": _file("x"), "b.py": _file("y")}
    assert _paths(context.manifest(f"Zone : `b.py`, `{odd}`\n`{odd}`", files))[0] == "b.py"


def test_a_path_over_the_brace_limit_still_cannot_leave_the_project():
    many = "{a,b}" * 40
    assert context.manifest(f"Zone : `../{many}`, `/{many}`", {}, on_disk=lambda p: True) == []


def test_a_task_reference_does_not_name_a_file():
    files = {"docs/billing.md": DOC, "lib/a.py": _file("x")}
    assert context.manifest("Blocked by: `billing.md`, billing.md", files) == []
    for text in ("Depends on: `billing.md`, `lib/a.py` being fixed", "Blocked by:\nThe bug is in `lib/a.py`"):
        assert _paths(context.manifest(text, files)) == ["lib/a.py"]


def test_files_of_closed_tasks():
    found = context.manifest("Follows the store.", {"a.py": _file("x")}, closed={"a.py": "changed by closed task old-one"})
    assert found[0].reasons == ["changed by closed task old-one"]


# --- one step around the seeds ----------------------------------------------

def test_neighbours_and_their_reasons():
    files = {"lib/core.py": _file("x", imports=["lib/base.py"]), "lib/base.py": _file("y"),
             "app.py": _file("z", imports=["lib/core.py"]), "test_core.py": _file("test_x", imports=["lib/core.py"]),
             "lib/far.py": _file("w"), "notes.txt": DOC, "once.txt": DOC, "AGENTS.md": DOC}
    pairs = {("lib/core.py", "notes.txt"): 4, ("lib/core.py", "once.txt"): 1}
    found = context.manifest("Zone : `lib/core.py`", files, pairs)
    reasons = {e.path: e.reasons[0] for e in found}
    assert reasons == {"lib/core.py": "in Zone", "lib/base.py": "imported by lib/core.py", "app.py": "imports lib/core.py",
                       "test_core.py": "tests lib/core.py", "notes.txt": "changed with lib/core.py in 4 commits",
                       "AGENTS.md": "nearest AGENTS.md of lib/core.py"}
    assert _entry(found, "notes.txt").confidence == "low"


def test_history_entries_that_name_a_seed():
    history = context.History("crew/HISTORY.md", [("first", 3, "Touched `lib/a.py`"), ("second", 9, "Nothing"),
                                                  ("third", 12, "`lib/{a,b}.py` moved")])
    found = context.manifest("Zone : `lib/a.py`", {"lib/a.py": _file("x")}, history=history)
    assert _entry(found, "crew/HISTORY.md").symbols == [("first", 3), ("third", 12)]


# --- words ------------------------------------------------------------------

@pytest.mark.parametrize("fts", [True, False])
def test_words_match_symbols_and_paths(fts, monkeypatch):
    if not fts:
        monkeypatch.setattr(context, "FTS", "no_such_module")
    files = {"a.py": _file("computeInvoice"), "billing/invoice_total.py": _file("x"), "c.py": _file("other")}
    found = context.manifest('The invoice "total" is wrong) OR *', files)
    assert _paths(found) == ["billing/invoice_total.py", "a.py"]
    assert found[1].reasons == ["words: invoice"] and found[1].confidence == "low"
    assert found[1].symbols == [("computeInvoice", 10)]


def test_metadata_lines_give_no_word():
    assert context.manifest("Execution: session model\nReview: deep", {"session_model.py": _file("deep")}) == []


# --- Context: line ----------------------------------------------------------

def test_context_line_forces_in_and_leaves_out():
    files = {"a.py": _file("x", imports=["b.py", "gen/c.py"]), "b.py": _file("y"), "gen/c.py": _file("z"), "d.md": DOC}
    found = context.manifest("Zone : `a.py`\nContext: `d.md`, !gen/ `!b.py`", files)
    assert _paths(found) == ["d.md", "a.py"]
    assert found[0].reasons == ["in Context"]


@pytest.mark.parametrize("text", [
    "Zone : lib/a.py", "Context (why): `lib/a.py` breaks", "Context matters here: see `lib/a.py`",
    "Zone : `b.py`\nZone of the tests: `lib/a.py`"])
def test_a_line_that_is_not_read_as_a_zone_still_names_its_paths(text):
    assert "lib/a.py" in _paths(context.manifest(text, {"lib/a.py": _file("x"), "b.py": _file("y")}))


def test_code_on_the_context_line_is_not_a_file_to_create():
    found = context.manifest("Context: `open_door()` fails when `x == 1`, see `lib/new.py`", {"a.py": _file("open_door")})
    assert [(e.path, e.new) for e in found] == [("lib/new.py", True), ("a.py", False)]
    assert found[1].reasons == ["defines open_door"]


@pytest.mark.parametrize("text", [
    "Zone : `lib/new.py`\nContext: !`lib/`", "Reads `secrets/x.pem`\nContext: !`secrets/`",
    "Reads `secrets/x.pem`\nContext: !`*.pem`", "Zone : `lib/`\nContext: !`lib/*.py`"])
def test_what_is_left_out_never_comes_back(text):
    assert context.manifest(text, {"lib/a.py": _file("x")}, on_disk=lambda p: p == "secrets/x.pem") == []


def test_a_context_line_may_end_like_a_sentence():
    files = {"lib/a.py": _file("x"), "b.py": _file("y"), "c.py": _file("z")}
    assert _paths(context.manifest("Context: see `lib/a.py`.", files)) == ["lib/a.py"]
    assert context.manifest("Context: !`lib/`. ... ./", files) == []


def test_context_line_wins_over_the_zone():
    assert context.manifest("Zone : `a.py`\nContext: !`a.py`", {"a.py": _file("x")}) == []


def test_prose_after_context_forces_nothing():
    assert context.manifest("Context: this and/or that", {"a.py": _file("x")}) == []


# --- copies, sensitive files, order -----------------------------------------

def test_a_copy_is_listed_only_when_named():
    files = {"crew/m.py": _file("go", "stop"), "scripts/m.py": _file("go", "stop"),
             "x.py": _file("x", imports=["crew/m.py", "scripts/m.py"])}
    blobs = {"crew/m.py": "1", "scripts/m.py": "1", "x.py": "2"}
    assert _paths(context.manifest("Zone : `x.py`", files, blobs=blobs)) == ["x.py", "crew/m.py"]
    assert "scripts/m.py" in _paths(context.manifest("Zone : `x.py`, `scripts/m.py`", files, blobs=blobs))
    assert len(context.manifest("Zone : `crew/`, `scripts/`", files, blobs=blobs)) == 2


def test_files_with_the_same_outline_are_not_copies():
    files = {f"app/{n}/page.tsx": _file("Page") for n in ("cart", "home", "user", "admin")}
    blobs = {path: str(i) for i, path in enumerate(files)}
    assert len(context.manifest("Zone : `app/`", files, blobs=blobs)) == 4
    assert not [e for e in context.manifest("See `Page`", files, blobs=blobs) if "defines Page" in e.reasons]


def test_empty_files_are_not_copies():
    empty = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    files = {f"p{i}/__init__.py": _file() for i in range(5)}
    assert context.manifest("Fix `__init__.py`", files, blobs=dict.fromkeys(files, empty)) == []


def test_a_sensitive_file_is_a_path_only():
    files = {"secrets/keys.py": _file("load_keys")}  # an index would leave it out: checked here all the same
    found = context.manifest("Zone : `secrets/keys.py`\nload_keys reads .env.local", files, on_disk=lambda p: p == ".env.local")
    assert {(e.path, tuple(e.symbols)) for e in found} == {("secrets/keys.py", ()), (".env.local", ())}


def test_order_does_not_depend_on_the_input_order():
    files = {f"m{i}.py": _file(f"f{i}", imports=["core.py"]) for i in range(9)}
    files["core.py"] = _file("core")
    pairs = {("core.py", f"m{i}.py"): 3 for i in range(9)}
    text = "Zone : `core.py`"
    backwards = context.manifest(text, dict(reversed(files.items())), dict(reversed(pairs.items())))
    assert context.manifest(text, files, pairs) == backwards


# --- rendering --------------------------------------------------------------

def _size(answer):
    return len(json.dumps(answer, ensure_ascii=False)) / 4


@pytest.mark.parametrize("budget", [context.MIN_BUDGET, 400, 1500, 100000])
def test_never_above_the_budget_nor_25_files(budget):
    files = {f"folder/é_{i:03}.py": _file(*(f"core_function_{i}_{j}" for j in range(9)), imports=["core.py"]) for i in range(60)}
    files["core.py"] = _file("core")
    entries = context.manifest("Zone : `core.py`\nThe core function.", files)
    answer = context.render(entries, budget, "missing")
    lines = answer["text"].splitlines()
    assert _size(answer) <= budget and answer["estimated_tokens"] <= budget
    assert lines[-1] == "Suggestions only: read anything else you need."
    assert answer["listed"] <= 25 and answer["candidates"] == len(entries)
    assert all(line.count(":") <= 6 for line in lines)
    if budget == 100000:
        assert answer["listed"] == 25


def test_a_line_and_a_lowered_confidence():
    entries = [context.Entry("a.py", True, ["in Zone", "tests b.py"], "high", [("go", 3), ("Box", 9)]),
               context.Entry("b\n.py", False, ["words: b"], "low", [])]
    assert context.render(entries, 1500, "ok")["text"].splitlines() == [
        "a.py (new) | go:3, Box:9 | in Zone; tests b.py | high", "'b\\n.py' | words: b | low", context.CLOSING]
    lowered = context.render(entries, 1500, "partial")["text"].splitlines()
    assert lowered[0] == context.NOTES["partial"] and lowered[1].endswith("| medium")


# --- command ----------------------------------------------------------------

@pytest.fixture
def task(project):  # noqa: F811
    """A project with a source, its test, one importer, and an open task about the source."""
    _write(project, "lib/core.py", b"def open_door():\n    pass\n")
    _write(project, "test_core.py", b"from lib import core\n\ndef test_it(): pass\n")
    _write(project, "app.py", b"from lib.core import open_door\n")
    _write(project, ".env", b"TOKEN=sk-token\n")
    _write(project, ".gitignore", b".env\ncrew/\n")
    _commit(project)
    _write(project, "lib/other.py", b"def closed_work(): pass\n")
    _commit(project)
    _write(project, "crew/TODO/my-task.md", b"# Door\nZone : `lib/core.py`\nBlocked by: `old-one.md`\nReads .env\n")
    return project


def _run(*argv):
    code, text = crew_tools.run(["context", *argv])
    return code, json.loads(text)


def test_without_an_index_it_answers_with_few_git_commands_and_creates_nothing(task, monkeypatch):
    """Starting Git is most of the time: a bound on it holds on a loaded machine, a duration does not."""
    calls = _record_runs(monkeypatch)
    code, answer = _run("my-task")
    assert len(calls) <= 8
    assert code == 0 and answer["state"] == "missing"
    assert context.NOTES["missing"] in answer["text"] and "lib/core.py | in Zone | medium" in answer["text"]
    assert not (task / "crew" / ".local").exists()


def test_with_an_index(task):
    assert index.update()["state"] == "ok"
    code, answer = _run("my-task.md")
    assert code == 0 and answer["state"] == "ok" and answer == _run("crew/TODO/my-task.md")[1]
    lines = answer["text"].splitlines()
    assert lines[0] == "lib/core.py | open_door:1 | in Zone | high"
    assert ".env | named in the task; sensitive name, path only | high" in lines
    assert any(line.startswith("test_core.py |") for line in lines) and any(line.startswith("app.py |") for line in lines)
    assert "sk-token" not in answer["text"]


def test_a_stale_index_is_said(task):
    index.update()
    _write(task, "lib/fresh.py", b"def fresh(): pass\n")
    assert _run("my-task")[1]["state"] == "partial"


def test_closed_task_gives_its_commits_and_paths(task):
    head = _git(task, "rev-parse", "--short", "HEAD")
    _write(task, "crew/CLAUDE_CONTEXT/HISTORY.md",
           f"# History\n\n## old-one \u2014 2026-01-02\nCommits {head}, deadbeef99. Files `{{app,none}}.py`.\n".encode())
    text = _run("my-task")[1]["text"]
    assert "lib/other.py | changed by closed task old-one" in text
    assert "app.py | named in the history of old-one" in text


def test_a_date_first_history_names_the_closed_task(task):
    _write(task, "crew/CLAUDE_CONTEXT/HISTORY.md",
           "# History\n\n## 2026-01-02 \u2014 old-one (batch x)\nFiles `app.py`.\n\n## 2026-01-01\nFiles `lib/other.py`.\n".encode())
    _write(task, "crew/TODO/my-task.md", b"Follows old-one, written on 2026-01-01.\n")
    text = _run("my-task")[1]["text"]
    assert "app.py | named in the history of old-one" in text
    assert "named in the history of 2026" not in text, "a day is not a closed task"


def test_several_closed_tasks_cost_no_more_git_commands(task, monkeypatch):
    first, second = _git(task, "rev-list", "HEAD").split()
    _write(task, "lib/last.py", b"")
    _commit(task)
    _write(task, "crew/CLAUDE_CONTEXT/HISTORY.md", f"## old-one\n{first}\n## old-two\n{second[:9]}, {_git(task, 'rev-parse', 'HEAD')}\n".encode())
    _write(task, "crew/TODO/my-task.md", b"Follows old-one and `old-two.md`\n")
    calls = _record_runs(monkeypatch)
    text = _run("my-task")[1]["text"]
    assert "lib/other.py | changed by closed task old-one" in text and "lib/last.py | changed by closed task old-two" in text
    assert len(calls) <= 8


def test_task_and_batch_zone_of_the_main_checkout(task, tmp_path, monkeypatch):
    """A worktree has neither the tasks nor the batches when Git ignores them."""
    _write(task, "crew/TODO/bare.md", b"# Something\n")
    _write(task, "crew/CLAUDE_BATCH.md", b"## Batch one\nZone : `app.py`\n\n1. `bare.md`\n")
    worktree = tmp_path / "wt"
    _git(task, "worktree", "add", "-q", str(worktree))
    monkeypatch.setattr(crewlib, "project_root", lambda: worktree)
    assert "app.py | in Zone of its batch" in _run("bare")[1]["text"]


def test_outside_git_only_what_the_task_names(tmp_path, monkeypatch):
    monkeypatch.setattr(crewlib, "project_root", lambda: tmp_path)
    monkeypatch.setattr(crewlib, "main_root", lambda: tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    _write(tmp_path, "a.py", b"")
    _write(tmp_path, "crew/TODO/t.md", b"Zone : `a.py`, `b.py`\n")
    code, answer = _run("t")
    assert code == 0 and answer["state"] == "unavailable"
    assert "a.py | in Zone | medium" in answer["text"] and "b.py (new) | in Zone" in answer["text"]


def test_unknown_task_and_small_budget_are_errors(task):
    assert _run("nothing")[0] == 1
    assert _run("my-task", "--budget", "10")[0] == 1
