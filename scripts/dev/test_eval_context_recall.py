# -*- coding: utf-8 -*-
"""Tests for eval_context_recall.py, on small repositories built here."""
import pathlib
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import eval_context_recall as ev  # noqa: E402 - makes crewlib importable
import crewlib  # noqa: E402
from test_crewlib_store import _git  # noqa: E402


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "dépôt test"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    return root


def _commits(root, *history):
    """Add these commits to HEAD's branch, in one Git call: [(title, {path: text, None when removed})],
    or (title, files, parent, branch). Returns their ids. The working tree stays empty."""
    out, blobs = [], lambda text: b"data %d\n%s\n" % (len(text.encode("utf-8")), text.encode("utf-8"))
    tips = {"main": _tip(root)}
    for n, (title, files, *place) in enumerate(history, 1):
        parents, branch = place or ([tips["main"]], "main")
        parents = [p if isinstance(p, str) else f":{p}" for p in parents if p]
        out.append(f"commit refs/heads/{branch}\nmark :{n}\ncommitter t <t@example.com> {1700000000 + n} +0000\n".encode())
        out.append(blobs(title))
        out += [f"{word} {p}\n".encode() for word, p in zip(["from", *["merge"] * len(parents)], parents)]
        for path, text in files.items():
            out.append(f"D {path}\n".encode() if text is None else f"M 100644 inline {path}\n".encode() + blobs(text))
        tips[branch] = n
    subprocess.run(["git", "fast-import", "--quiet", "--export-marks=marks"], cwd=root, input=b"".join(out),
                   capture_output=True, timeout=60, check=True)
    marks = dict(line.split() for line in (root / "marks").read_text().splitlines())
    (root / "marks").unlink()
    return [marks[f":{n}"] for n in range(1, len(history) + 1)]


def _tip(root):
    ref = root / ".git/refs/heads/main"
    return ref.read_text().strip() if ref.exists() else None


def _case(root, commit, rev="HEAD"):
    return next(c for c in ev.cases(root, rev) if c.commit == commit)


BASE = {"a.py": "import b\n", "b.py": "def two(): pass\n", "c.py": "def three(): pass\n", "d.py": "x = 1\n"}
BOTH = [(f"both {n}", {"a.py": f"a = {n}\n", "b.py": f"b = {n}\n"}) for n in range(4)]


def test_a_case_is_the_repository_before_the_commit(repo):
    _, commit = _commits(repo, ("start", BASE),
                         ("change", {"a.py": "import c\n", "b.py": "def new(): pass\n", "new.py": "y = 1\n"}))
    case = _case(repo, commit)
    assert (case.title, case.seed, case.truth) == ("change", "a.py", {"b.py"})  # new.py cannot be found
    assert set(case.files) == set(BASE)
    assert case.files["a.py"].imports == [("b", "b.py")]
    assert [s.name for s in case.files["b.py"].symbols] == ["two"]


def test_a_later_commit_never_changes_a_result(repo):
    *_, commit = _commits(repo, ("start", BASE), *BOTH[:2], ("tested", {"a.py": "a = 9\n", "d.py": "d = 9\n"}))
    before = _case(repo, commit)
    _commits(repo, *((f"later {n}", {"a.py": f"import d  # {n}\n", "d.py": f"def tested(): return {n}\n"}) for n in range(4)))
    after = _case(repo, commit)
    assert after == before
    assert after.pairs == {("a.py", "b.py"): 2}  # not the commit tested, nor the later ones
    assert ev.measure(after, ev.suggested(after)) == ev.measure(before, ev.suggested(before))


def test_the_past_agrees_with_the_engine(repo, monkeypatch):
    """Same files, symbols, imports and co-changes as the index of a checkout of the parent."""
    monkeypatch.setattr(crewlib, "project_root", lambda: repo)
    monkeypatch.setattr(crewlib, "main_root", lambda: repo)
    (repo / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)  # its store
    _, parent, commit = _commits(
        repo, ("start", {**BASE, "web/tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}',
                         "web/main.ts": 'import {x} from "@/x"\n', "web/src/x.ts": "export const x = 1\n"}),
        ("both", {"a.py": "import d\n", "b.py": "b = 1\n"}),
        ("tested", {"a.py": "a = 9\n", "d.py": "d = 9\n", "web/tsconfig.json": "{}"}))
    _git(repo, "-c", "core.autocrlf=false", "reset", "-q", "--hard", parent)
    assert ev.index.update()["state"] == "ok"
    engine = {p: f for p, f in ev.index.view()["files"].items() if not p.startswith("crew/")}
    case = _case(repo, commit, commit)
    assert case.files == engine
    assert case.files["web/main.ts"].imports == [("@/x", "web/src/x.ts")]
    assert case.pairs == ev.index.cochanges(case.files)


def test_commits_left_out(repo):
    start = {**BASE, "crew/hook.py": "h = 1\n", "scripts/hook.py": "h = 1\n", "gen.py": "# do not edit\n",
             "crew/TODO/INDEX.md": "1\n"}
    made = _commits(
        repo, ("start", start), ("one file", {"a.py": "a = 1\n"}),
        ("with its mirror", {"crew/hook.py": "h = 2\n", "scripts/hook.py": "h = 2\n"}),
        ("generated files", {"a.py": "a = 2\n", "gen.py": "# do not edit\nx = 1\n", "crew/TODO/INDEX.md": "2\n"}),
        ("wide", {f"w{i}.py": "w = 1\n" for i in range(21)} | {"a.py": "a = 3\n", "b.py": "b = 3\n"}),
        ("side", {"c.py": "c = 4\n", "d.py": "d = 4\n"}, [1], "side"),
        ("merge", {"c.py": "c = 4\n", "d.py": "d = 4\n"}, [5, 6], "main"))
    assert [c.commit for c in ev.cases(repo, "main")] == [made[5]]


def test_a_listed_mirror_counts_as_its_source(repo):
    _, commit = _commits(repo, ("start", {"crew/hook.py": "h = 1\n", "scripts/hook.py": "h = 0\n", "a.py": "a = 1\n"}),
                         ("t", {"a.py": "a = 2\n", "crew/hook.py": "h = 2\n", "scripts/hook.py": "h = 2\n"}))
    case = _case(repo, commit)
    assert case.truth == {"crew/hook.py"}
    result = ev.measure(case, ev._entries(["scripts/hook.py", "crew/hook.py", "a.py"], "x"))
    assert (result.listed, result.recall, result.precision, result.first) == (["crew/hook.py"], 1, 1, 1)


def test_the_most_recent_commits_oldest_first(repo):
    _, *made = _commits(repo, ("start", BASE), *BOTH)
    assert [c.commit for c in ev.cases(repo, "HEAD", limit=3)] == made[1:]
    assert [[c.commit for c in half] for half in ev.halves(ev.cases(repo, "HEAD"))] == [made[:2], made[2:]]


def test_references(repo):
    _, commit = _commits(repo, ("start", {"x/a.py": "a = 1\n", "x/b.py": "b = 1\n", "y/door.py": "c = 1\n",
                                          "y/d.py": "def open_door(): pass\n"}),
                         ("open the door", {"x/a.py": "a = 2\n", "y/d.py": "d = 2\n"}))
    case = _case(repo, commit)
    assert ev.listed(case, ev.same_folder(case)) == ["x/b.py"]
    assert ev.listed(case, ev.title_words(case)) == ["y/d.py", "y/door.py"]
    assert ev.listed(case, ev.title_words(case, symbols=False)) == ["y/door.py"]


def test_measures_of_a_list_without_any_useful_file(repo):
    case = _case(repo, _commits(repo, ("start", BASE), BOTH[0])[-1])
    bad, good = ev.measure(case, ev._entries(["c.py"], "x")), ev.measure(case, ev._entries(["c.py", "b.py"], "x"))
    assert (bad.recall, bad.precision, bad.first) == (0, 0, None)
    assert (good.recall, good.precision, good.first) == (1, 0.5, 2)
    figures = ev.summary([bad, good, good])
    assert (figures["median recall"], figures["median first"], figures["none"]) == (1, 2, 1 / 3)
    assert ev.measure(case, []).precision == 0


@pytest.mark.parametrize("total, ours, best, expected", [
    (100, 0.6, 0.45, "go"), (100, 0.59, 0.1, "no-go"), (100, 0.9, 0.8, "no-go"), (29, 1, 0, "not conclusive"),
    (30, 1, 0, "go")])
def test_decision(total, ours, best, expected):
    newer = {"suggested files": ours, "same folder": best, "title words": 0, "title words, paths only": 1}
    assert ev.decide(total, {m: {"median recall": r} for m, r in newer.items()}) == expected


def test_tuning_keeps_only_real_gains():
    points = {kind: ev.context.WEIGHTS[kind][0] for kind in ("test", "import")}

    def qualities(tries):
        """Better with 4 times the points of `test`; with twice those of `import`, by less than the minimum."""
        return [(0.5 + 0.1 * (w["test"][0] == 4 * points["test"])
                 + ev.MIN_GAIN / 2 * (w["import"][0] == 2 * points["import"]), 0) for w in tries]
    assert ev._tune(qualities, lambda line: None) == {"test": 4 * points["test"]}


def test_tuning_sees_the_older_half_only(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(ev, "cases", lambda root, rev: ["old 1", "old 2", "new 1", "new 2"])
    monkeypatch.setattr(ev, "tune", lambda half: seen.extend(half) or {})
    ev.main(["--tune"])
    assert seen == ["old 1", "old 2"] and "none" in capsys.readouterr().out


def test_tuning_restores_the_weights(repo):
    _commits(repo, ("start", BASE), *BOTH[:3])
    before = dict(ev.context.WEIGHTS)
    ev.tune(ev.cases(repo, "HEAD"), say=lambda line: None)
    assert ev.context.WEIGHTS == before


def test_same_figures_twice_and_nothing_written(repo, monkeypatch):
    monkeypatch.setattr(ev.index.store, "open", None)
    _commits(repo, ("start", BASE), *BOTH[:3])
    _git(repo, "-c", "core.autocrlf=false", "reset", "-q", "--hard")
    (repo / "a.py").write_text("edited", encoding="utf-8")
    (repo / "untracked.py").write_text("x", encoding="utf-8")

    def state():
        files = {p: p.stat().st_mtime_ns for p in repo.rglob("*") if p.is_file()}
        return files, (repo / ".git/HEAD").read_text(encoding="utf-8")
    before = state()
    first = ev.report(ev.cases(repo, "HEAD"))
    assert ev.report(ev.cases(repo, "HEAD")) == first
    assert "3 commits" in first and "decision: not conclusive" in first
    assert state() == before


def test_no_usable_commit(repo):
    _commits(repo, ("start", BASE))
    assert "not conclusive" in ev.report(ev.cases(repo, "HEAD"))


def test_an_unknown_commit_is_refused(repo):
    _commits(repo, ("start", BASE))
    with pytest.raises(SystemExit, match="git log failed"):
        ev.cases(repo, "nowhere")
