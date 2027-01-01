# -*- coding: utf-8 -*-
"""Tests for crewlib/index.py: real Git repositories and a real store, in paths with a space
and an accent."""
import ast
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
import tracemalloc

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
import crewlib  # noqa: E402
from crewlib import index, store  # noqa: E402
from test_crewlib_store import _commit, _git, _write  # noqa: E402


@pytest.fixture(scope="module")
def empty_repo(tmp_path_factory):
    """A repository on `main` with no commit, copied by each test: starting Git is slow on Windows."""
    root = tmp_path_factory.mktemp("template")
    _git(root, "init", "-q", "-b", "main", "--template=")
    with (root / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write("[core]\n\tautocrlf = false\n[user]\n\tname = t\n\temail = t@example.invalid\n")
    return root


@pytest.fixture
def project(empty_repo, tmp_path, monkeypatch):
    """<tmp>/dépôt é: project root and main checkout, its store included."""
    root = tmp_path / "dépôt é"
    shutil.copytree(empty_repo, root)
    (root / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    monkeypatch.setattr(crewlib, "project_root", lambda: root)
    monkeypatch.setattr(crewlib, "main_root", lambda: root)
    return root


def _names(path):
    return {s.name for s in index.view()["files"][path].symbols}


def _targets(path):
    return dict(index.view()["files"][path].imports)


def _dump():
    """Every value of the database, as text."""
    with store.open(index.tables) as st:
        return "\n".join(repr(st.read(f"SELECT * FROM {t}")) for t in ("blob", "symbol", "import", "commit_files"))


# --- parsers ----------------------------------------------------------------

def test_python_symbols_have_kind_line_and_signature():
    note, symbols, targets = index.parse("python", b"import os\n\nasync def go(a, /, b=1, *args, c, d='sk-token', **kw):\n    pass\n\n"
                            b"class Box(Base):\n    def get(self):\n        def inner(): pass\n\n"
                            b"if os.name:\n    def cond(): pass\n")
    assert symbols == [
        ("go", "function", 3, "(a, /, b, *args, c, d, **kw)"), ("Box", "class", 6, "(Base)"),
        ("Box.get", "method", 7, "(self)"), ("cond", "function", 11, "()")]
    assert "sk-token" not in repr(symbols)


def test_typescript_symbols():
    note, symbols, targets = index.parse("typescript", b"""\
import React from 'react'
export default async function Page({ a, b }: Props) {}
export const LIMIT = 3, other = 4
const local = 1
const helper = async (x: number) => x
function plain(a, b) {}
export abstract class Shape<T> {}
export interface Props { a: string }
export type Id = string
export enum Color { Red }
export { local as renamed, type Foo }
  function nested() {}
""")
    assert {s.name: s.kind for s in symbols} == {"Page": "function", "LIMIT": "const", "helper": "function", "plain": "function",
                               "Shape": "class", "Props": "interface", "Id": "type", "Color": "enum",
                               "renamed": "export", "Foo": "export"}
    assert [(s.line, s.signature) for s in symbols if s.name == "plain"] == [(6, "(a, b)")]


def test_javascript_ignores_comments_templates_and_globs():
    note, symbols, targets = index.parse("javascript", b"/*\nexport function commented() {}\nimport x from './no'\n*/\n"
                            b"const glob = 'src/**/*.ts'\nexport function real() {} // it's\n"
                            b"const t = `\nexport function templated() {}\n`\n"
                            b"module.exports.common = 1\nexport default function () {}\n")
    assert {s.name: s.kind for s in symbols} == {"real": "function", "common": "export", "default": "function"}
    assert targets == []


def test_javascript_default_values_are_not_stored():
    note, symbols, targets = index.parse("javascript", b"export function f(token = 'sk-token') {}\nexport function g(a = 12345) {}\n")
    assert {s.name for s in symbols} == {"f", "g"}
    assert "sk-token" not in repr(symbols) and "12345" not in repr(symbols)


@pytest.mark.parametrize("language,data", [
    ("python", b"\xef\xbb\xbfdef one():\r\n    pass\r\n\r\ndef two():\r\n    pass\r\n"),
    ("typescript", b"\xef\xbb\xbfexport function one() {}\r\n\r\n\r\nexport function two() {}\r\n"),
])
def test_crlf_and_bom(language, data):
    assert [(s.name, s.line) for s in index.parse(language, data)[1]] == [("one", 1), ("two", 4)]


@pytest.mark.parametrize("text", [
    "const re = /`/g", "const re = /[/*]/", "x.replace(/['\"`]/g, '')", "const f = () => /\\/*`/", "  return /`/",
    "const half = a / b // `", "const quoted = '`'"])
def test_regex_literals_hide_nothing(text):
    data = f"{text}\nimport x from './x'\nexport function after() {{}}\nconst t = `a`\n/* end */\n".encode()
    _, symbols, targets = index.parse("javascript", data)
    assert [(s.name, s.line) for s in symbols if s.name == "after"] == [("after", 3)]
    assert targets == ["./x"]


@pytest.mark.parametrize("opener", ["const a = <code>src/*</code>", "const a = <p>one ` alone</p>", "/* a */ x ` /* b"])
def test_an_opener_never_closed_hides_nothing(opener):
    _, symbols, targets = index.parse("typescript", f"{opener}\nimport x from './x'\nexport function after() {{}}\n".encode())
    assert ([s.name for s in symbols], targets) == (["after"], ["./x"])


@pytest.mark.parametrize("line", [
    "export const LIMIT_{} = {}", "export interface A{} {{\n  a: string\n}}", "x{} = /[/*]/", "x{} = \\`", "/* {}", "export {{",
    "import a{}", "export default a{}"])
def test_parsing_time_is_linear(line):
    """No line ends with `;`: a pattern that looks for the end of a statement would scan the whole file."""
    data = "\n".join(line.replace("{}", str(i)).replace("{{", "{").replace("}}", "}") for i in range(20_000)).encode()
    start = time.perf_counter()
    index.parse("typescript", data)
    assert time.perf_counter() - start < 5


@pytest.mark.parametrize("line,excluded", [
    ("# Code generated by protoc. DO NOT EDIT.", True), ("// This file was generated by a tool", True),
    ("/* @generated */", True), ("# Reads the files generated by protoc.", False)])
def test_generated_marker(line, excluded):
    language = "python" if line[0] == "#" else "javascript"
    assert (index.parse(language, line.encode() + b"\n")[0] == "generated") is excluded


# --- imports ----------------------------------------------------------------

def test_a_sensitive_import_keeps_the_package_that_holds_it():
    data = b"from .my_secret import a\nfrom ..my_secret import b\nfrom ...my_secret import c\nfrom ..pkg.my_secret import d\n"
    assert index.parse("python", data)[2] == [".", "..", "...", "..pkg"]


def test_python_imports_are_resolved_in_the_view(project):
    for path in ("pkg/__init__.py", "pkg/mod.py", "pkg/sub/__init__.py", "pkg/sub/deep.py", "src/lib.py", "tools/helper.py",
                 "pkg/json.py"):
        _write(project, path, b"")
    _write(project, "pkg/sub/user.py", b"from . import deep\nfrom .. import mod\nfrom ..mod import thing\nimport pkg.sub.deep\n"
                                       b"from pkg import missing\nimport lib\nimport json, requests\n"
                                       b"def lazy():\n    from .deep import *\n")
    _write(project, "tools/run.py", b"import helper\n")
    index.update()
    assert _targets("pkg/sub/user.py") == {
        ".deep": "pkg/sub/deep.py", "..mod": "pkg/mod.py", "..mod.thing": "pkg/mod.py", "pkg.sub.deep": "pkg/sub/deep.py",
        "pkg.missing": "pkg/__init__.py", "lib": "src/lib.py", "json": None, "requests": None}
    assert _targets("tools/run.py") == {"helper": "tools/helper.py"}


def test_javascript_imports_are_resolved_in_the_view(project):
    for path in ("src/b.ts", "src/ui/index.tsx", "src/c.js", "lib/d.ts", "src/e.ts"):
        _write(project, path, b"export const x = 1\n")
    _write(project, "tsconfig.json", b'{\n  // comment\n  "compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"], "d": ["lib/d"],},},\n}')
    _write(project, "src/a.ts", b"import {\n  x,\n} from './b.js'\nimport './ui'\nexport * from './c.js'\nconst d = require('d')\n"
                                b"const e = import('@/e')\nimport fs from 'node:fs'\nimport out from '../../outside'\n")
    index.update()
    assert _targets("src/a.ts") == {"./b.js": "src/b.ts", "./ui": "src/ui/index.tsx", "./c.js": "src/c.js", "d": "lib/d.ts",
                                    "@/e": "src/e.ts", "node:fs": None, "../../outside": None}


def test_a_broken_tsconfig_leaves_imports_unresolved(project):
    _write(project, "tsconfig.json", b'{"compilerOptions": {"paths": [1]')
    _write(project, "a.ts", b"import x from '@/b'\nimport y from './b'\n")
    _write(project, "b.ts", b"")
    index.update()
    assert _targets("a.ts") == {"@/b": None, "./b": "b.ts"}


# --- what is left out -------------------------------------------------------

def test_sensitive_files_are_in_no_table_and_not_in_the_view(project):
    _git(project, "commit", "-q", "--allow-empty", "-m", "first")
    for path in (".env", ".env.local.py", "server.key", "cert.PEM", "my_secret.py", "credentials/a.py"):
        _write(project, path, b"def leaked(): pass\n")
    _write(project, "ok.py", b"import my_secret\nfrom credentials.a import x\nfrom conf import SECRET_KEY\ndef fine(): pass\n")
    _write(project, "conf.py", b"")
    _write(project, "ok.ts", b"import './.env.local'\nimport './server.key?raw'\nimport 'https://u:tok@h/x.js'\nimport './fine'\n")
    _commit(project)
    index.update()
    assert set(index.view()["files"]) == {"ok.py", "ok.ts", "conf.py"}
    assert _targets("ok.py") == {"conf": "conf.py"}
    assert _targets("ok.ts") == {"./fine": None}
    dump = _dump()
    assert "fine" in dump and "ok.py" in dump
    for word in ("leaked", ".env", "server.key", "PEM", "secret", "credentials", "tok@"):
        assert word.lower() not in dump.lower()
    assert index.status()["skipped"]["sensitive"] == {"count": 6}


@pytest.mark.parametrize("name,data,reason", [
    ("big.py", b"x = 1\n" * 200_000, "larger than 1 MB"),
    ("huge.py", b"x = 1\n" * 500_000, "larger than 1 MB"),
    ("min.js", b"export function a() {}\n" + b"a();" * 2000, "minified"),
    ("gen.py", b"# Code generated by tool. DO NOT EDIT.\ndef a(): pass\n", "generated"),
    ("bin.py", b"def a(): pass\n\0", "binary"),
    ("bad.py", b"def a(:\n", "syntax error"),
], ids=["large", "huge", "minified", "generated", "binary", "syntax"])
def test_files_kept_as_path_only(project, name, data, reason):
    _write(project, name, data)
    assert index.update()["state"] == "ok"
    entry = index.view()["files"][name]
    assert (entry.note, entry.symbols, entry.imports) == (reason, [], [])
    assert index.status()["skipped"][reason] == {"count": 1, "paths": [name]}
    assert index.update()["parsed"] == 0


def test_ignored_files_and_symlinks_are_left_out(project):
    _write(project, ".gitignore", b"ignored.py\n")
    _write(project, "ignored.py", b"def a(): pass\n")
    _write(project, "real.py", b"")
    target = _write(project, "target", b"../outside.py")
    blob = _git(project, "hash-object", "-w", str(target))
    target.unlink()
    _git(project, "add", "-A")
    _git(project, "update-index", "--add", "--cacheinfo", f"120000,{blob},link.py")
    _git(project, "commit", "-q", "-m", "c")
    _git(project, "checkout", "--", "link.py")
    index.update()
    assert set(index.view()["files"]) == {".gitignore", "real.py"}
    assert index.status()["skipped"]["symlink"] == {"count": 1, "paths": ["link.py"]}


def test_other_files_are_path_only(project):
    _write(project, "notes é.md", b"# title\n")
    assert index.update()["parsed"] == 0
    assert index.view()["files"]["notes é.md"] == (None, None, [], [])


# --- content addressing -----------------------------------------------------

def test_known_branches_renames_and_reverts_parse_nothing(project):
    _write(project, "a.py", b"def one(): pass\n")
    _commit(project)
    _git(project, "checkout", "-q", "-b", "other")
    _write(project, "a.py", b"def two(): pass\n")
    _commit(project)
    assert index.update()["parsed"] == 1
    _git(project, "checkout", "-q", "main")
    assert index.update()["parsed"] == 1
    for branch, name in (("other", "two"), ("main", "one")):
        _git(project, "checkout", "-q", branch)
        assert index.update()["parsed"] == 0
        assert _names("a.py") == {name}
    _git(project, "mv", "a.py", "b.py")
    assert index.update()["parsed"] == 0
    assert _names("b.py") == {"one"}


def test_an_uncommitted_edit_is_visible_until_reverted(project):
    path = _write(project, "a.py", b"def one(): pass\n")
    _commit(project)
    index.update()
    before = index.view()
    path.write_bytes(b"def edited(): pass\n")
    index.update()
    assert _names("a.py") == {"edited"}
    path.write_bytes(b"def one(): pass\n")
    assert index.view() == before


def test_same_content_in_two_languages(project):
    _write(project, "a.py", b"")
    _write(project, "a.ts", b"")
    index.update()
    assert [index.view()["files"][p].language for p in ("a.py", "a.ts")] == ["python", "typescript"]


@pytest.mark.parametrize("edited", [b"def two(): pass\n", b"x = 1\n" * 500_000], ids=["small", "huge"])
def test_content_that_is_not_the_blob_is_never_cached(project, monkeypatch, edited):
    """File edited between the listing and the reading."""
    path = _write(project, "a.py", b"def one(): pass\n")
    real = index.gitstate.blobs

    def racing(root=None):
        found = real(root)
        path.write_bytes(edited)
        return found
    monkeypatch.setattr(index.gitstate, "blobs", racing)
    out = index.update()
    assert (out["parsed"], out["state"], out["pending"]) == (0, "partial", 1)


def test_crlf_checkout_of_an_lf_blob_is_indexed(project):
    _write(project, ".gitattributes", b"*.py text eol=crlf\n")
    _write(project, "a.py", b"def one(): pass\r\n")
    _commit(project)
    assert index.update()["state"] == "ok"
    assert _names("a.py") == {"one"}


def test_a_new_parser_version_parses_again(project, monkeypatch):
    _write(project, "a.py", b"def one(): pass\n")
    index.update()
    monkeypatch.setattr(index, "PARSER", index.PARSER + 1)
    assert index.update()["parsed"] == 1
    assert _names("a.py") == {"one"}


def test_python_syntax_depends_on_the_interpreter(project, monkeypatch):
    """`type A = int` is an error for 3.11, not for the 3.13 session that shares the store."""
    _write(project, "a.py", b"def one(): pass\n")
    _write(project, "a.js", b"")
    index.update()
    monkeypatch.setattr(index.sys, "version_info", (3, 99))
    assert index.update()["parsed"] == 1


def test_an_uncommitted_file_under_another_filter_is_indexed(project):
    _write(project, ".gitattributes", b"*.py ident\n")
    _write(project, "a.py", b"# $Id: 1234 $\ndef one(): pass\n")
    assert index.update()["state"] == "ok"
    assert _names("a.py") == {"one"}


def test_a_committed_file_in_another_encoding_is_read_as_git_stores_it(project):
    _write(project, ".gitattributes", b"*.py text working-tree-encoding=UTF-16LE\n")
    _write(project, "a.py", "def one(): pass\n".encode("utf-16-le"))
    _commit(project)
    index.update()
    assert _names("a.py") == {"one"}


def test_rows_deleted_by_the_store_retention_are_parsed_again(project):
    _write(project, "a.py", b"import os\ndef one(): pass\n")
    index.update()
    with store.open(index.tables) as st:
        st.write(lambda db: db.execute("UPDATE blob SET at = 0"))
    assert store.prune()["rows"] == {"blob": 1}
    with store.open(index.tables) as st:
        assert st.read("SELECT (SELECT count(*) FROM symbol) + (SELECT count(*) FROM import)") == [(0,)]
    assert index.update()["parsed"] == 1


# --- co-changes and tests ---------------------------------------------------

def test_cochanges_count_pairs_and_ignore_wide_commits(project):
    def change(*names):
        for name in names:
            _write(project, name, os.urandom(8).hex().encode())
        _commit(project)
    change("a é.py", "root.md")  # no parent: the first commit, or the cut of a shallow clone, holds every file
    change("a é.py", "b.md")
    change("a é.py", "b.md", "gone.py")
    old = _git(project, "rev-parse", "HEAD")
    change("a é.py", "c.py")
    change("a é.py", "c.py", *(f"wide/{i}.py" for i in range(29)))
    (project / "gone.py").unlink()
    _commit(project)
    index.update()
    files = index.view()["files"]
    assert index.cochanges(files) == {("a é.py", "b.md"): 2, ("a é.py", "c.py"): 1}
    assert index.cochanges(files, rev=old) == {("a é.py", "b.md"): 2}
    assert index.update()["commits_read"] == 0


def test_test_links_by_name_and_by_import(project):
    _write(project, "crew/lib/store.py", b"")
    _write(project, "crew/lib/other.py", b"")
    _write(project, "mirror/lib/store.py", b"")
    _write(project, "crew/test_lib_store.py", b"from lib import other\n")
    _write(project, "web/a.ts", b"")
    _write(project, "web/a.test.ts", b"import './a'\n")
    _write(project, "web/b.js", b"")
    _write(project, "web/__tests__/b.js", b"")
    index.update()
    assert index.test_links(index.view()["files"]) == {
        "crew/lib/store.py": {"crew/test_lib_store.py": "name"},
        "crew/lib/other.py": {"crew/test_lib_store.py": "import"},
        "web/a.ts": {"web/a.test.ts": "name+import"},
        "web/b.js": {"web/__tests__/b.js": "name"}}


# --- update, status, failures ----------------------------------------------

def test_a_spent_budget_gives_a_partial_index_that_resumes(project):
    for i in range(3):
        _write(project, f"{i}.py", f"def f{i}(): pass\n".encode())
    _commit(project)
    first = index.update(budget=0)
    assert (first["state"], first["parsed"], first["pending"]) == ("partial", 1, 2)
    assert index.status()["state"] == "partial"
    assert index.status()["coverage"] == {"indexed": 1, "total": 3, "label": "measured"}
    assert [index.update(budget=0)["parsed"] for _ in range(3)] == [1, 1, 0]
    last = index.status()
    assert (last["state"], last["pending"], last["commits_pending"]) == ("ok", 0, 0)
    assert last["last_write_at"] > 0


def test_status_before_any_update(project):
    _write(project, "a.py", b"")
    out = index.status()
    assert (out["state"], out["pending"], out["last_write_at"]) == ("missing", 1, None)


def test_a_repository_without_commit(project):
    assert index.update()["state"] == "ok"
    assert index.cochanges({}) == {}


def test_a_project_below_the_git_root(project, monkeypatch):
    _write(project, "sub é/a.py", b"from b import x\n")
    _write(project, "sub é/b.py", b"def x(): pass\n")
    _write(project, "outside.py", b"")
    _git(project, "commit", "-q", "--allow-empty", "-m", "first")
    _commit(project)
    (project / "sub é" / "crew").mkdir()
    monkeypatch.setattr(crewlib, "project_root", lambda: project / "sub é")
    index.update()
    view = index.view()
    assert set(view["files"]) == {"a.py", "b.py"}
    assert _targets("a.py") == {"b.x": "b.py"}
    assert index.cochanges(view["files"]) == {("a.py", "b.py"): 1}


def test_outside_git_or_without_store_it_is_unavailable(tmp_path, project, monkeypatch):
    (tmp_path / "plain").mkdir()
    for out in (index.update(tmp_path / "plain"), index.status(tmp_path / "plain"), index.view(tmp_path / "plain")):
        assert out["state"] == "unavailable" and out["reason"]
        assert out.get("ok") is not False
    monkeypatch.setattr(crewlib, "main_root", lambda: tmp_path / "missing")
    for out in (index.update(), index.status(), index.view()):
        assert out["state"] == "unavailable" and out["reason"]


def test_cli(project, capsys):
    _write(project, "a.py", b"def one(): pass\n")
    out = index.cli(["update", "--budget", "5"])
    assert (out["ok"], out["state"], out["parsed"]) == (True, "ok", 1)
    status = index.cli(["status"])
    assert (status["ok"], status["state"]) == (True, "ok")
    json.dumps(status)


# --- acceptance -------------------------------------------------------------

def test_this_repository(project):
    """95% of the top-level Python functions, 90% of the TS exports listed by hand."""
    source = CREW.parent
    listed = subprocess.run(["git", "ls-files", "-z", "*.py", "hooks/*.ts"], cwd=source, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=60).stdout.decode("utf-8").split("\0")
    paths = [p for p in listed if p and (source / p).is_file()]
    if not paths:
        pytest.skip("not run from the repository")
    for path in paths:
        _write(project, path, (source / path).read_bytes())
    assert index.update()["state"] == "ok"
    files = index.view()["files"]
    expected = {(p, n.name) for p in paths if p.endswith(".py") for n in ast.parse((source / p).read_bytes()).body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    found = {(p, s.name) for p, f in files.items() for s in f.symbols}
    assert len(expected) > 100
    assert len(expected & found) >= 0.95 * len(expected)
    exports = {(p, n) for p, names in EXPORTS.items() if p in files for n in names.split()
               if n in (source / p).read_text(encoding="utf-8")}  # else renamed since the list was made
    assert len(exports) > 30
    assert len(exports & found) >= 0.9 * len(exports)


EXPORTS = {  # read in the files, 2026-12-23
    "hooks/register.ts": "bandFaultState formatCrewUiOverview register",
    "hooks/mods/usage-band.ts": "UsageSnapshot usageBandState formatUsageLine registerUsageBand register",
    "hooks/mods/agent-flow.ts": "SubagentRunStatus SubagentExecutionNode CREW_PERSONA_DEFAULT_TOOLS AgentFlowState"
                                " agentFlowState detectSubagentLaunch statusIcon formatAgentNodeLine registerAgentFlow register",
    "hooks/mods/crew-radar.ts": "SESSIONS_LOCK_REL_PATH CrewRadarState crewRadarState formatCrewRadarLine"
                                " formatCrewRadarCompact parseIgnoredSlugs parseCollabOn pollCrewRadar registerCrewRadar register",
    "hooks/mods/batch-eta-cost.ts": "BATCH_METRICS_REL_PATH CompletedTaskMetric InFlightTaskMetric BatchMetricsFile"
                                    " BatchEtaSnapshot batchEtaState parseBatchMetrics computeBatchEta registerBatchEtaCost register",
}


def test_ten_thousand_files(project):
    stream = [b"commit refs/heads/main\ncommitter t <t@example.invalid> 1700000000 +0000\ndata 1\nc\n"]
    for folder in range(100):
        (project / f"d{folder}").mkdir()
        for i in range(100):
            data = (f"import os\nfrom d{folder} import m{(i + 1) % 100}\n\n" + "".join(
                f"def f{folder}_{i}_{n}(a, b):\n    return a + b\n\n" for n in range(5))).encode()
            (project / f"d{folder}" / f"m{i}.py").write_bytes(data)
            stream.append(b"M 100644 inline d%d/m%d.py\ndata %d\n%s\n" % (folder, i, len(data), data))
    # Much faster than `git add` of 10 000 files, for the same result.
    subprocess.run(["git", "fast-import", "--quiet"], cwd=project, input=b"".join(stream), capture_output=True,
                   timeout=60, check=True)
    _git(project, "read-tree", "HEAD")
    _git(project, "update-index", "-q", "--refresh")
    tracemalloc.start()  # makes the first index slower than it is: the limit holds even so
    start = time.perf_counter()
    out = index.update(budget=600)  # not what is tested: more than 60 s on a saturated laptop, 16 s at most on the CI
    first = time.perf_counter() - start
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert (out["state"], out["parsed"]) == ("ok", 10_000)
    start = time.perf_counter()
    assert index.update()["parsed"] == 0
    again = time.perf_counter() - start
    tracemalloc.start()
    view = index.view()
    peak = max(peak, tracemalloc.get_traced_memory()[1])
    tracemalloc.stop()
    print(f"first {first:.1f} s, again {again:.2f} s, peak {peak / 1e6:.0f} MB")
    assert len(view["files"]) == 10_000
    assert peak < 300e6
    if os.environ.get("CI"):  # elsewhere the antivirus and other sessions decide: starting Git may take 1 s
        assert first < 60 and again < 2
