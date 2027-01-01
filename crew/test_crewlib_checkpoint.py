# -*- coding: utf-8 -*-
"""Tests for crewlib/checkpoint.py: real Git repositories, in paths with a space and an accent."""
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

import pytest

CREW = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
import crew_hook as h  # noqa: E402
from crewlib import checkpoint, store  # noqa: E402
from test_crewlib_store import _commit, _git  # noqa: E402

TASK = """# Add the parser
Zone : `src/`
Verification: python -m pytest tests -q

## Actions
- [x] Read the format.
- [ ] Write the parser.
- [ ] Document it.

```text
- [ ] an example, not an action
```

## Evidence
- unit: PASS — python -m pytest tests -q, 12 passed
"""
NOTES = {"decisions": ["Keep the regex"], "failed_approaches": ["ast: too slow"], "next_action": "Write parse()"}


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _point_at(monkeypatch, project, main):
    """The engine as started in `project`, a checkout of `main`."""
    ctx = project / "crew" / "CLAUDE_CONTEXT"
    monkeypatch.setattr(h, "ROOT", project)
    monkeypatch.setattr(h, "MAIN_ROOT", main)
    monkeypatch.setattr(h, "CTX", ctx)
    monkeypatch.setattr(h, "LOCKS_FILE", main / "crew" / "CLAUDE_CONTEXT" / "crew_lock.json")


@pytest.fixture(scope="module")
def templates(tmp_path_factory):
    """Project with the task `t` in progress, before and after its first commit. Built once and
    copied by each test: starting Git is slow on Windows."""
    base = tmp_path_factory.mktemp("templates")
    root = base / "bare"
    (root / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    _write(root, "crew/CURRENT_TASKS/t.md", TASK)
    _write(root, "src/a.py", "a = 1\n")
    _write(root, "src/b.py", "b = 1\n")
    _git(root, "init", "--template=", "-q", "-b", "main")
    with (root / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write("[core]\n\tautocrlf = false\n[user]\n\tname = t\n\temail = t@example.invalid\n")
    shutil.copytree(root, base / "repo")
    _commit(base / "repo")
    return base


def _copy(templates, name, tmp_path, monkeypatch):
    root = (tmp_path / "dépôt é").resolve()
    shutil.copytree(templates / name, root)
    _point_at(monkeypatch, root, root)
    return root


@pytest.fixture
def bare(templates, tmp_path, monkeypatch):
    """A crew project in a repository without any commit."""
    return _copy(templates, "bare", tmp_path, monkeypatch)


@pytest.fixture
def repo(templates, tmp_path, monkeypatch):
    """The same, committed on `main`."""
    return _copy(templates, "repo", tmp_path, monkeypatch)


@pytest.fixture
def plain(tmp_path, monkeypatch):
    """The same project without Git, for what does not depend on it."""
    root = (tmp_path / "projet é").resolve()
    (root / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    _write(root, "crew/CURRENT_TASKS/t.md", TASK)
    _point_at(monkeypatch, root, root)
    monkeypatch.setattr(checkpoint, "_git_part", lambda root: {"worktree": str(root), "branch": None, "head": None,
                                                               "files": None, "file_count": None, "git_error": "no git"})
    return root


def _old(root, slug):
    """A checkpoint file last written 40 days ago."""
    path = _write(root, f"crew/.local/checkpoints/{slug}.json", "{}")
    os.utime(path, (time.time() - 40 * store.DAY_SEC,) * 2)


def _notes(root, notes):
    return str(_write(root.parent, "notes.json", json.dumps(notes, ensure_ascii=False)))


def _save(root, notes=None, task="t"):
    out = checkpoint.cli(["save", task, *(["--notes", _notes(root, notes)] if notes is not None else [])])
    assert out["ok"], out
    return out


def _show(task="t"):
    out = checkpoint.cli(["show", task])
    assert len(json.dumps(out, ensure_ascii=False)) <= checkpoint.SHOW_CHARS
    return out


def _saved(root, task="t"):
    return json.loads((root / "crew" / ".local" / "checkpoints" / f"{task}.json").read_text(encoding="utf-8"))


# --- automatic part ---------------------------------------------------------

def test_the_automatic_part_describes_the_task_and_the_checkout(repo):
    _write(repo, "src/a.py", "a = 2\n")
    _write(repo, "src/neuf é.py", "n = 1\n")
    (repo / "src" / "b.py").unlink()
    _write(repo, "crew/KNOWLEDGE/k1.md", "---\ncategory: rule\ntask: t\n---\nbody\n")
    _write(repo, "crew/KNOWLEDGE/k2.md", "---\r\ntask: `t.md`\r\n---\r\nbody\r\n")
    _write(repo, "crew/KNOWLEDGE/k3.md", "---\ntask: other\n---\ntask: t\n")
    _save(repo)
    entry = _saved(repo)["checkpoints"][0]
    assert entry["title"] == "Add the parser"
    assert entry["done"] == ["Read the format."]
    assert entry["remaining"] == ["Write the parser.", "Document it."]
    assert entry["test"] == {"command": "python -m pytest tests -q", "status": "PASS"}
    assert entry["evidence"] == ["unit: PASS — python -m pytest tests -q, 12 passed"]
    assert entry["knowledge"] == ["k1", "k2"]
    assert (entry["branch"], entry["head"]) == ("main", _git(repo, "rev-parse", "HEAD"))
    assert pathlib.Path(entry["worktree"]) == repo
    files = entry["files"]
    assert files["src/a.py"] == _git(repo, "hash-object", "src/a.py")
    assert files["src/neuf é.py"] == _git(repo, "hash-object", "src/neuf é.py")
    assert files["src/b.py"] is None


def test_the_test_status_is_unknown_without_a_matching_evidence_line(plain):
    _write(plain, "crew/CURRENT_TASKS/t.md", TASK.split("## Evidence")[0])
    _save(plain)
    assert _saved(plain)["checkpoints"][0]["test"] == {"command": "python -m pytest tests -q", "status": None}


def test_no_file_content_is_saved(repo):
    _write(repo, "src/a.py", "MARKER_IN_FILE = 1\n")
    _write(repo, "crew/CURRENT_TASKS/t.md", TASK + "\nMARKER_IN_TASK\n")
    _save(repo, NOTES)
    assert "MARKER" not in json.dumps(_saved(repo))


def test_sensitive_files_and_crew_bookkeeping_are_not_listed(repo):
    for rel in (".env.local", "conf/my_Secret.txt", "k.pem", "crew/TODO/x.md", "crew/CLAUDE_BATCH.md",
                "crew/CLAUDE_CONTEXT/HISTORY.md", "crew/CLAUDE_CONTEXT/crew_lock.json", "crew/engine.py"):
        _write(repo, rel, "x\n")
    _save(repo)
    assert list(_saved(repo)["checkpoints"][0]["files"]) == ["crew/engine.py"]


def test_a_secret_in_the_task_file_is_hidden(plain):
    _write(plain, "crew/CURRENT_TASKS/t.md", "# T\n- [ ] use ghp_" + "a1" * 20 + " to log in\n")
    _save(plain)
    assert "a1a1a1" not in json.dumps(_saved(plain))
    assert "github-token" in _saved(plain)["checkpoints"][0]["remaining"][0]


def test_repository_without_commit(bare):
    _save(bare)
    assert _saved(bare)["checkpoints"][0]["head"] is None
    assert _show()["freshness"] == "fresh"
    _commit(bare)
    assert _show()["freshness"] == "fresh"  # same content, now committed
    _write(bare, "src/c.py", "c\n")
    out = _show()
    assert (out["freshness"], out["changed"]) == ("stale", ["src/c.py"])


def test_missing_task_file_saves_the_rest_and_says_so(repo):
    out = checkpoint.cli(["save", "typo"])
    assert out["ok"] is False and out["saved"] is True and "typo.md" in out["error"]
    assert _saved(repo, "typo")["checkpoints"][0]["branch"] == "main"


def test_without_git_the_task_part_is_saved(tmp_path, monkeypatch):
    root = tmp_path / "plain"
    (root / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    _write(root, "crew/CURRENT_TASKS/t.md", TASK)
    _point_at(monkeypatch, root, root)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    _save(root, NOTES)
    out = _show()
    assert out["freshness"] == "unknown" and out["remaining"] and out["next_action"] == ["Write parse()"]


def test_nothing_is_saved_in_a_crew_folder_that_is_not_a_project(plain):
    (plain / "crew" / "CLAUDE_CONTEXT").rmdir()
    out = checkpoint.save("t")
    assert (out["ok"], out["saved"]) == (False, False) and "no crew project in" in out["error"]
    assert [p.name for p in (plain / "crew").iterdir()] == ["CURRENT_TASKS"]


@pytest.mark.parametrize("task", ["../t", "a/b", "", "..", "t\n"])
def test_invalid_task_names_are_refused(plain, task):
    for action in ("save", "show"):
        out = checkpoint.cli([action, task])
        assert out["ok"] is False and "invalid" in out["error"]
    assert not (plain / "crew" / ".local").exists()


# --- notes ------------------------------------------------------------------

def test_notes_are_kept_unless_replaced(plain):
    _save(plain, NOTES)
    _save(plain)
    assert _show()["decisions"] == ["Keep the regex"]
    _save(plain, {"next_action": ["Test it"], "failed_approaches": []})
    out = _show()
    assert out["next_action"] == ["Test it"] and out["decisions"] == ["Keep the regex"]
    assert "failed_approaches" not in out


def test_notes_from_stdin_with_a_bom(plain, monkeypatch):
    data = b"\xef\xbb\xbf" + json.dumps({"decisions": ["é"]}, ensure_ascii=False).encode("utf-8")
    read, write = os.pipe()
    os.write(write, data)
    os.close(write)
    with os.fdopen(read, encoding="cp1252") as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        assert checkpoint.cli(["save", "t", "--notes", "-"])["ok"]
    assert _show()["decisions"] == ["é"]


@pytest.mark.parametrize("notes, word", [
    (["a"], "object"), ({"mood": ["x"]}, "mood"), ({"decisions": [1]}, "decisions"), ({"decisions": {"a": 1}}, "decisions"),
    ({"decisions": ["x" * 301]}, "300"), ({"constraints": ["x"] * 11}, "10"),
])
def test_invalid_notes_are_refused_with_the_reason(tmp_path, notes, word):
    with pytest.raises(ValueError, match=word):
        checkpoint._read_notes(_notes(tmp_path, notes))


def test_invalid_notes_save_the_automatic_part_and_keep_the_old_notes(repo):
    _save(repo, NOTES)
    _write(repo, "src/a.py", "a = 3\n")
    out = checkpoint.cli(["save", "t", "--notes", _notes(repo, {"decisions": ["fine"], "mood": ["x"]})])
    assert out["ok"] is False and out["saved"] is True and "mood" in out["error"]
    out = _show()
    assert out["freshness"] == "fresh" and out["decisions"] == ["Keep the regex"]


def test_notes_that_are_not_json_or_missing(tmp_path):
    path = _write(tmp_path, "bad.json", "{not json")
    for arg in (str(path), str(tmp_path / "nowhere.json")):
        with pytest.raises(ValueError, match="notes unreadable"):
            checkpoint._read_notes(arg)


SECRETS = {
    "private-key": "-----BEGIN RSA PRIVATE KEY-----",
    "aws-key": "AKIA" + "ABCDEFGH12345678",
    "github-token": "ghp_" + "a1" * 18,
    "api-key": "sk-ant-api03-" + "Ab1" * 10,
    "slack-token": "xoxb-" + "1234567890-abcdef",
    "google-key": "AIza" + "Sy1" * 11 + "ab",
    "jwt": "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc",
    "url-credentials": "postgres://admin:" + "hunter2@db/prod",
    "gitlab-token": "glpat-" + "a1B2" * 5,
    "npm-token": "npm_" + "a1B2" * 9,
    "bearer-token": "Authorization: Bearer " + "a1B2" * 6,
    "assigned-secret": "DB_PASSWORD=" + "hunter2222",
}


@pytest.mark.parametrize("name", SECRETS)
def test_secrets_are_recognized(name):
    assert checkpoint.secret_in("use " + SECRETS[name] + " here") == name


def test_a_note_that_looks_like_a_secret_is_refused_by_name(plain):
    secret = SECRETS["github-token"]
    out = checkpoint.cli(["save", "t", "--notes", _notes(plain, {"decisions": ["use " + secret]})])
    assert out["ok"] is False and out["saved"] is True and "github-token" in out["error"]
    assert secret not in json.dumps([out, _saved(plain)])


def test_a_password_without_user_name_in_an_url():
    assert checkpoint.secret_in("redis://:" + "hunter2@cache/0") == "url-credentials"


@pytest.mark.parametrize("text", [
    "aws_secret_access_key = wJalrXUtnFEMI/" + "K7MDENG/bPxRfiCYEXAMPLEKEY", "SECRET_KEY=abc123" + "def456", "PRIVATE_KEY=abc123" + "def456",
    '{"api-key": "abc123' + 'def456"}', "password=" + "correcthorse",
    "SENDGRID_API_KEY=SG.abcDEF" + "123456.ghiJKL7890123", "VAULT_TOKEN=hvs.CAESIJ" + "abc123def456", "token=MTk4NjIy." + "Cl2FMQ.ZnCjm1XVW7",
    "db_password2: hunter" + "2222",
])
def test_assigned_secrets(text):
    assert checkpoint.secret_in(text) == "assigned-secret"


@pytest.mark.parametrize("text", [
    "token=request.headers", "api_key=settings.API_KEY2", "login(password=password)", "token: src/auth2.py", "password=$DB_PASSWORD2",
    "token=get_token2(user)", "password=<your-password1>", "max_tokens: 200000",
    "tokenizer: cl100k_base", "password_hashing: argon2id", "token_type=oauth2_bearer", "password=os.environ['DB']",
    "pytest tests/test_auth.py::TestToken::test_refresh2",
    "The token: refreshed at each login", "password: never logged", "secret scanning stays in CI",
    "see https://example.com/a@b", "task-based api key rotation", "sk-ip this step",
])
def test_ordinary_notes_are_not_secrets(text):
    assert checkpoint.secret_in(text) is None


@pytest.mark.parametrize("text", ["a" * 8000, "token" * 1600, "token=" * 1400, "a_" * 4000, "secret=a." * 900])
def test_a_long_text_is_searched_quickly(text):
    start = time.process_time()
    checkpoint.secret_in(text)
    assert time.process_time() - start < 1


# --- freshness --------------------------------------------------------------

def test_edit_then_revert(repo):
    _save(repo)
    _write(repo, "src/a.py", "a = 2\n")
    out = _show()
    assert (out["freshness"], out["changed"]) == ("stale", ["src/a.py"])
    _write(repo, "src/a.py", "a = 1\n")
    assert _show()["freshness"] == "fresh"


def test_a_file_already_modified_when_saved(repo):
    _write(repo, "src/a.py", "a = 2\n")
    _save(repo)
    assert _show()["freshness"] == "fresh"
    _write(repo, "src/a.py", "a = 1\n")  # back to the commit: not the saved state
    assert _show()["changed"] == ["src/a.py"]


def test_committing_the_saved_state_keeps_it_fresh(repo):
    _write(repo, "src/a.py", "a = 2\n")
    (repo / "src" / "b.py").unlink()
    _save(repo)
    _commit(repo)
    assert _show()["freshness"] == "fresh"


def test_a_commit_made_since_is_seen(repo):
    _save(repo)
    _write(repo, "src/a.py", "a = 2\n")
    _write(repo, "src/é.py", "e\n")
    _commit(repo)
    assert _show()["changed"] == ["src/a.py", "src/é.py"]


def test_closing_or_ticking_the_task_does_not_make_it_stale(repo):
    _save(repo)
    _write(repo, "crew/CURRENT_TASKS/t.md", TASK.replace("[ ] Write", "[x] Write"))
    assert _show()["freshness"] == "fresh"


def test_same_content_is_not_a_change(repo):
    """Listed by Git (line endings, staged then restored) with the content of the saved commit."""
    _git(repo, "config", "core.autocrlf", "true")
    _write(repo, "src/a.py", "a = 1\r\n")
    _save(repo)
    _write(repo, "src/a.py", "a = 1\n")
    _write(repo, "src/b.py", "b = 2\n")
    _git(repo, "add", "src/b.py")
    _write(repo, "src/b.py", "b = 1\n")
    assert _show()["freshness"] == "fresh"
    _write(repo, "src/b.py", "b = 3\r\n")
    assert _show()["changed"] == ["src/b.py"]


def test_a_change_to_a_sensitive_file_is_seen_but_not_named(repo):
    _write(repo, "src/credentials_form.py", "c = 1\n")
    _save(repo)
    _commit(repo)
    assert _show()["freshness"] == "fresh"
    _write(repo, "src/credentials_form.py", "c = 2\n")
    out = _show()
    assert out["freshness"] == "stale" and "sensitive" in out["reason"]
    assert "credentials_form" not in json.dumps([out, _saved(repo)])


def test_git_failure_is_not_a_missing_worktree(repo, monkeypatch):
    _save(repo)
    monkeypatch.setattr(checkpoint.gitstate, "_git", lambda *a, **k: None)
    assert _show()["freshness"] == "unknown"


def test_detached_head(repo):
    _git(repo, "checkout", "-q", "--detach")
    _save(repo)
    assert _show()["freshness"] == "fresh"
    _git(repo, "checkout", "-q", "main")
    assert _show()["freshness"] == "branch mismatch"


def test_project_below_the_git_root(repo, monkeypatch):
    sub = repo / "app"
    (sub / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
    _write(sub, "crew/CURRENT_TASKS/t.md", TASK)
    _write(sub, "a.py", "a = 1\n")
    _commit(repo)
    _point_at(monkeypatch, sub, sub)
    _save(sub)
    _write(sub, "a.py", "a = 2\n")
    _write(repo, "src/a.py", "a = 2\n")  # another project of the repository
    assert _show()["changed"] == ["a.py"]
    _commit(repo)
    assert _show()["changed"] == ["a.py"]


def test_a_file_git_cannot_hash_is_said_not_checked(repo, monkeypatch):
    _write(repo, "src/a.py", "a = 2\n")
    real = checkpoint.gitstate.blobs
    monkeypatch.setattr(checkpoint.gitstate, "blobs", lambda root: {p: b for p, b in real(root).items() if p != "src/a.py"})
    _save(repo)
    out = _show()
    assert out["freshness"] == "fresh" and "not checked" in out["reason"] and "src/a.py" in out["reason"]


def test_a_task_of_another_batch_is_described_from_its_own_worktree(repo, monkeypatch):
    for name in ("one", "two"):
        _git(repo, "worktree", "add", "-q", "-b", name, str(repo.parent / name))
    h.save_locks({"sessions": {"s": {"tasks": ["t.md"], "worktree": "../two"}}})
    _point_at(monkeypatch, (repo.parent / "one").resolve(), repo)
    _save(repo)
    assert _saved(repo)["checkpoints"][0]["branch"] == "two"


def test_saved_commit_gone(repo):
    _save(repo)
    path = repo / "crew" / ".local" / "checkpoints" / "t.json"
    data = _saved(repo)
    data["checkpoints"][0]["head"] = "1" * 40
    path.write_text(json.dumps(data), encoding="utf-8")
    out = _show()
    assert out["freshness"] == "stale" and "1111111" in out["reason"]


@pytest.mark.parametrize("head", ["--output=stolen", "HEAD", "1" * 39, 5])
def test_a_forged_commit_id_is_unreadable(plain, head):
    entry = {"at": 1, "notes": {}, "worktree": str(plain), "head": head, "files": {}}
    _write(plain, "crew/.local/checkpoints/t.json", json.dumps({"checkpoints": [entry]}))
    out = _show()
    assert out["ok"] is False and "unreadable" in out["error"]


@pytest.mark.parametrize("name", ["//nowhere.invalid/share/x", "../x", "a/../../x", "/x"])
def test_a_forged_file_name_is_unreadable(plain, name):
    entry = {"at": 1, "notes": {}, "worktree": str(plain), "head": None, "files": {name: None}}
    _write(plain, "crew/.local/checkpoints/t.json", json.dumps({"checkpoints": [entry]}))
    out = _show()
    assert out["ok"] is False and "unreadable" in out["error"]


def test_the_known_path_is_used_not_the_saved_one(repo, monkeypatch):
    """`link/..` is not the same folder for the system and as text."""
    _save(repo)
    data = _saved(repo)
    data["checkpoints"][0]["worktree"] = str(repo / "src") + os.sep + ".."
    _write(repo, "crew/.local/checkpoints/t.json", json.dumps(data))
    ran, real = [], checkpoint.gitstate._git
    monkeypatch.setattr(checkpoint.gitstate, "_git", lambda cwd, *a, **k: ran.append(str(cwd)) or real(cwd, *a, **k))
    assert _show()["freshness"] == "fresh"
    assert set(ran) == {str(repo)}


def test_git_never_runs_in_a_folder_that_is_not_a_checkout_of_the_project(repo, monkeypatch):
    _save(repo)
    data = _saved(repo)
    _write(repo, "vendor/x.txt", "x")
    ran, real = [], pathlib.Path.is_dir
    monkeypatch.setattr(pathlib.Path, "is_dir", lambda path: ran.append(path) if "nowhere" in str(path) else real(path))
    monkeypatch.setattr(checkpoint.gitstate, "_git", lambda cwd, *a, **k: ran.append(cwd))
    for folder in (repo / "vendor", repo.parent, "//nowhere.invalid/share"):  # a network path is not even looked at
        data["checkpoints"][0]["worktree"] = str(folder)
        _write(repo, "crew/.local/checkpoints/t.json", json.dumps(data))
        out = _show()
        assert out["freshness"] == "worktree missing" and "not a checkout" in out["reason"]
    assert ran == []


def test_a_lock_naming_a_foreign_folder_is_ignored(plain, monkeypatch):
    (plain.parent / "foreign").mkdir()
    seen, real = [], pathlib.Path.is_dir
    monkeypatch.setattr(pathlib.Path, "is_dir", lambda path: seen.append(path) if "nowhere" in str(path) else real(path))
    for folder in ("../foreign", "//nowhere.invalid/share", 5):
        h.save_locks({"sessions": {"s": {"tasks": ["t.md"], "worktree": folder}}})
        _save(plain)
        assert _saved(plain)["checkpoints"][0]["worktree"] == str(plain)
    assert seen == []


def test_a_worktree_no_session_holds_is_still_a_checkout(repo):
    wt = (repo.parent / "wt é").resolve()
    _git(repo, "worktree", "add", "-q", "-b", "x", str(wt))
    h.save_locks({"sessions": {"s": {"tasks": ["t.md"], "worktree": "../wt é"}}})
    _save(repo)
    h.save_locks({"sessions": {}})
    assert _show()["freshness"] == "fresh"


def test_branch_mismatch(repo):
    _save(repo)
    _git(repo, "checkout", "-q", "-b", "other")
    out = _show()
    assert out["freshness"] == "branch mismatch" and "main" in out["reason"] and "other" in out["reason"]


def test_worktree_of_the_task_then_removed(repo, monkeypatch):
    """Session started in the main checkout: the task's own worktree is described."""
    wt = repo.parent / "wt é"
    _git(repo, "worktree", "add", "-q", "-b", "crew/x", str(wt))
    h.save_locks({"sessions": {"s": {"tasks": ["t.md"], "worktree": "../wt é"}}})
    _write(wt, "src/a.py", "a = 5\n")
    _save(repo)
    entry = _saved(repo)["checkpoints"][0]
    assert entry["branch"] == "crew/x" and list(entry["files"]) == ["src/a.py"]
    assert _show()["freshness"] == "fresh"
    _point_at(monkeypatch, wt.resolve(), repo)  # seen from the worktree: same store
    assert _show()["freshness"] == "fresh"
    _point_at(monkeypatch, repo, repo)
    _git(repo, "worktree", "remove", "--force", str(wt))
    assert _show()["freshness"] == "worktree missing"


def test_more_than_200_modified_files(repo):
    for i in range(201):
        _write(repo, f"gen/{i:03}.txt", f"{i}\n")
    _save(repo)
    entry = _saved(repo)["checkpoints"][0]
    assert entry["file_count"] == 201
    out = _show()
    assert out["freshness"] == "fresh" and out["file_count"] == 201 and out["files"] == [f"gen/{i:03}.txt" for i in range(20)]
    _write(repo, "gen/150.txt", "changed\n")  # beyond the 20 shown
    assert _show()["changed"] == ["gen/150.txt"]
    _write(repo, "gen/150.txt", "150\n")
    _commit(repo)
    assert _show()["freshness"] == "fresh"


# --- output -----------------------------------------------------------------

def test_no_checkpoint_is_not_an_error(plain):
    out = _show()
    assert out["ok"] is True and out["freshness"] == "none"
    assert not (plain / "crew" / ".local").exists()


def test_show_starts_with_the_freshness_and_says_files_are_not_backed_up(repo):
    _write(repo, "src/a.py", "a = 2\n")
    _save(repo, NOTES)
    out = _show()
    assert list(out)[:2] == ["ok", "freshness"]
    assert "not backed up" in out["note"]
    assert out["files"] == ["src/a.py"] and "omitted" not in out


@pytest.mark.parametrize("char", ["x", "\"", "é", "\x01", "\udc80"])
def test_any_characters_fit(plain, char):
    text = [char * 300] * 50
    entry = {"at": time.time(), "title": text[0], "branch": text[0], "worktree": str(plain / "gone") + "é" * 300, "head": "1" * 40,
             "files": {f"{char}{i}": None for i in range(200)}, "file_count": 200, "test": {"command": text[0], "status": None},
             "notes": {k: text[:10] for k in checkpoint.NOTE_KEYS}, "remaining": text, "done": text, "evidence": text, "knowledge": text}
    _write(plain, "crew/.local/checkpoints/t.json", json.dumps({"checkpoints": [entry]}))
    out = checkpoint.cli(["show", "t"])
    printed = json.dumps(out, ensure_ascii=False).encode("utf-8", "backslashreplace").decode("utf-8")
    assert len(printed) <= checkpoint.SHOW_CHARS
    assert out["freshness"] == "worktree missing" and out["next_action"]


def test_the_largest_checkpoint_fits_and_names_what_is_left_out(repo):
    actions = "".join(f"- [ ] {i} {'x' * 400}\n- [x] {i} {'x' * 400}\n" for i in range(80))
    evidence = "".join(f"- c{i}: PASS — {'x' * 400}\n" for i in range(40))
    _write(repo, "crew/CURRENT_TASKS/t.md", f"# {'x' * 400}\nVerification: {'x' * 400}\n{actions}\n## Evidence\n{evidence}")
    for i in range(190):
        _write(repo, f"{'d' * 60}/{i}.txt", "x\n")
    _save(repo, {k: ["x" * 300] * 10 for k in checkpoint.NOTE_KEYS})
    for i in range(190):
        _write(repo, f"{'d' * 60}/{i}.txt", "y\n")
    out = _show()  # checks the size
    assert out["freshness"] == "stale" and out["changed"] and out["changed_count"] == 190
    assert out["next_action"] and out["remaining"] and out["omitted"]["remaining"] > 0


# --- storage ----------------------------------------------------------------

def test_the_last_3_are_kept_newest_first(repo):
    for i in range(5):
        _save(repo, {"next_action": str(i)})
    assert [c["notes"]["next_action"] for c in _saved(repo)["checkpoints"]] == [["4"], ["3"], ["2"]]
    names = {p.name for p in (repo / "crew" / ".local" / "checkpoints").iterdir()}
    assert not [n for n in names if n.endswith(".tmp")]
    assert _git(repo, "status", "--porcelain") == ""  # invisible to Git


def test_a_failed_write_leaves_the_previous_checkpoint(plain, monkeypatch):
    _save(plain, NOTES)
    def refuse(*_):
        raise OSError("disk full")
    monkeypatch.setattr(checkpoint.os, "replace", refuse)
    out = checkpoint.cli(["save", "t"])
    assert out["ok"] is False and out["saved"] is False and "disk full" in out["error"]
    monkeypatch.undo()
    folder = plain / "crew" / ".local" / "checkpoints"
    assert json.loads((folder / "t.json").read_text(encoding="utf-8"))["checkpoints"][0]["notes"]["decisions"]
    assert not list(folder.glob("*.tmp"))


@pytest.mark.parametrize("text", ["", "{", "[]", '{"checkpoints": 3}', '{"checkpoints": [1]}', '{"checkpoints": [{}]}'])
def test_an_unreadable_checkpoint_is_reported(plain, text):
    _write(plain, "crew/.local/checkpoints/t.json", text)
    out = _show()
    assert out["ok"] is False and "unreadable" in out["error"]


def test_an_unreadable_checkpoint_is_replaced(plain):
    _write(plain, "crew/.local/checkpoints/t.json", "{")
    assert "unreadable" in _save(plain)["warning"]
    assert _show()["remaining"]


def test_parallel_saves_lose_no_notes(repo):
    keys = ("decisions", "constraints", "open_questions")
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(repo)}
    procs = []
    for k in keys:
        path = _write(repo.parent, f"{k}.json", json.dumps({k: [k]}))
        procs.append(subprocess.Popen([sys.executable, str(CREW / "crew_tools.py"), "checkpoint", "save", "t", "--notes", str(path)],
                                      env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
    for p in procs:
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0, (out, err)
    assert _saved(repo)["checkpoints"][0]["notes"] == {k: [k] for k in keys}


# --- retention --------------------------------------------------------------

def _history(root, *entries):
    text = "# History\n\n<!-- ## commented — 2001-01-01 -->\n" + "".join(f"## {s} — {d}\nWhat: x\n\n" for s, d in entries)
    _write(root, "crew/CLAUDE_CONTEXT/HISTORY.md", text)


def _days_ago(n):
    return (datetime.date.today() - datetime.timedelta(days=n)).isoformat()


def test_checkpoints_of_tasks_closed_long_ago_are_deleted(plain):
    for slug in ("old", "recent", "reopened", "closed-again", "commented", "unknown"):
        _old(plain, slug)
    _write(plain, "crew/CURRENT_TASKS/reopened.md", "# r\n")
    _history(plain, ("closed-again", _days_ago(2)), ("old", _days_ago(15)), ("recent", _days_ago(13)),
             ("reopened", _days_ago(30)), ("closed-again", _days_ago(40)))
    assert checkpoint.cli(["prune"]) == {"ok": True, "deleted": ["old"]}
    left = {p.stem for p in (plain / "crew" / ".local" / "checkpoints").glob("*.json")}
    assert left == {"recent", "reopened", "closed-again", "commented", "unknown"}


def test_retention_reads_a_date_first_history(plain):
    for slug in ("old", "recent"):
        _old(plain, slug)
    _history(plain, (_days_ago(13), "recent (batch « x »)"), (_days_ago(15), "old (batch « x »)"), (_days_ago(15), " "))
    assert checkpoint.cli(["prune"]) == {"ok": True, "deleted": ["old"]}


def test_a_save_applies_the_retention(plain):
    _old(plain, "old")
    _history(plain, ("old", _days_ago(15)))
    _save(plain)
    assert not (plain / "crew" / ".local" / "checkpoints" / "old.json").exists()


def test_a_task_reopened_in_its_batch_worktree_is_kept(plain):
    _write(plain.parent / "wt", "crew/CURRENT_TASKS/t2.md", "# t2\n")
    _write(plain, ".git/worktrees/wt/gitdir", f"{(plain.parent / 'wt' / '.git').as_posix()}\n")
    h.save_locks({"sessions": {"s": {"tasks": ["t2.md"], "worktree": "../wt"}}})
    _old(plain, "t2")
    _history(plain, ("t2", _days_ago(30)))
    assert checkpoint.cli(["prune"])["deleted"] == []


def test_a_checkpoint_just_saved_is_never_pruned(plain):
    _history(plain, ("gone", _days_ago(30)))
    assert checkpoint.cli(["save", "gone"])["saved"] is True
    assert _saved(plain, "gone")


def test_a_checkpoint_saved_after_the_closure_is_kept(plain):
    _save(plain)
    (plain / "crew" / "CURRENT_TASKS" / "t.md").unlink()
    _history(plain, ("t", _days_ago(30)))
    assert checkpoint.cli(["prune"])["deleted"] == []


def test_prune_without_any_checkpoint_creates_nothing(plain):
    assert checkpoint.cli(["prune"]) == {"ok": True, "deleted": []}
    assert not (plain / "crew" / ".local").exists()


def test_abandoned_temporary_files_are_deleted(plain):
    tmp = _write(plain, "crew/.local/checkpoints/t.json.1.tmp", "{")
    fresh = _write(plain, "crew/.local/checkpoints/t.json.2.tmp", "{")
    os.utime(tmp, (time.time() - 2 * store.DAY_SEC,) * 2)
    checkpoint.cli(["prune"])
    assert not tmp.exists() and fresh.exists()
