# -*- coding: utf-8 -*-
"""End-to-end tests of the V2 engine (docs/v2/e2e-results.md): real Git repositories and processes, no engine import.

The engine is driven as Claude Code and the skills do, by its command line, in a temporary project with its own home folder. The
reference is the real 1.9.0 engine, taken from the Git history: a shallow clone does not have it (`fetch-depth: 0` in CI).

`python scripts/dev/test_v2_e2e.py` measures the PreToolUse guard against 1.9.0 instead (20 runs each, alternated).
"""
import collections
import concurrent.futures
import datetime
import io
import json
import os
import pathlib
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import typing

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
V190 = "0d554acb4c6916c8969efe70aedd22384d264a58"
VERSION = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
TASK, SESSION = "add-parser", "session-a"
ENGINE_DATA = re.compile(  # in crew/, but not the user's: engine files, and state that the hook rewrites at every turn
    r"crew/(crew_\w+\.py|spec_to_task_hook\.py|crewlib/.*|dashboard\.bat|\.local/.*|(.*/)?__pycache__/.*"
    r"|CLAUDE_CONTEXT/(LIFECYCLE\.md|CYCLE_DE_VIE\.md|SCAFFOLD_VERSION\.json))")


# --- a project and its engine ---------------------------------------------------------------------

def _run(cmd, cwd, env=None, stdin=None):
    return subprocess.run([str(c) for c in cmd], cwd=str(cwd), env=env, input=stdin or "", capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)


def _must(done):
    """`done`, which had to succeed. Not an assertion: a broken setup is not the failure that an `xfail` expects."""
    if done.returncode:
        raise RuntimeError(f"{done.args} -> {done.returncode}\n{done.stdout}\n{done.stderr}")
    return done


def _clean_env(*prefixes):
    return {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", *prefixes))}


def _git(cwd, *args):
    """Git on the repository of `cwd` only: run from a Git hook, GIT_DIR names the developer's repository."""
    env = {**_clean_env(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return _must(_run(["git", *args], cwd, env)).stdout.strip()


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _task(title, *lines):
    return "\n".join([f"# {title}", *lines, "", "## Actions", "- [ ] Write it", "- [ ] Test it", ""])


class World:
    """A project, its home folder, and the engine that serves it (`engine`: folder of crew_hook.py)."""

    def __init__(self, base, engine):
        self.base, self.engine = base, engine
        self.root, self.home = base / "mon projét", base / "home"
        self.config = self.home / ".claude"
        self.config.mkdir(parents=True, exist_ok=True)
        self.codes = []  # exit codes of the crew_hook.py commands
        self.env = {**_clean_env("CLAUDE", "CREW_"), "HOME": str(self.home), "USERPROFILE": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config),
                    "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_NOSYSTEM": "1"}

    def command(self, script, *args):
        return [sys.executable, self.engine / script, *args]

    def environ(self, session=SESSION, root=None):
        return {**self.env, "CLAUDE_PROJECT_DIR": str(root or self.root), "CLAUDE_CODE_SESSION_ID": session}

    def hook(self, *args, session=SESSION, root=None) -> typing.Any:
        """Answer of a crew_hook.py command, None when it prints nothing."""
        done = _run(self.command("crew_hook.py", *args), root or self.root, self.environ(session, root))
        self.codes.append(done.returncode)
        return json.loads(done.stdout) if done.stdout.strip() else None

    def tool(self, *args, session=SESSION, root=None, stdin=None) -> typing.Any:
        """Answer of a crew_tools.py command; it must not fail."""
        done = _must(_run(self.command("crew_tools.py", *args), root or self.root, self.environ(session, root), stdin))
        return json.loads(done.stdout) if done.stdout.strip() else None

    def event(self, name, session=SESSION, root=None, **payload):
        """A hook event, as Claude Code sends it: the finished process."""
        payload = {"session_id": session, "hook_event_name": name, "transcript_path": str(self.transcript(session)), **payload}
        return _run(self.command("crew_hook.py"), root or self.root, self.environ(session, root), json.dumps(payload))

    def together(self, *calls):
        """Finished processes of commands run at the same time. A call: session, script, arguments."""
        with concurrent.futures.ThreadPoolExecutor(len(calls)) as pool:
            return list(pool.map(lambda call: _run(self.command(*call[1:]), self.root, self.environ(call[0])), calls))

    def locks(self):
        """{session: tasks}"""
        path = self.root / "crew" / "CLAUDE_CONTEXT" / "crew_lock.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"sessions": {}}
        return {session: info["tasks"] for session, info in data["sessions"].items()}

    def transcript(self, session=SESSION):
        return self.config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.root)) / f"{session}.jsonl"

    def request(self, tokens, session=SESSION):
        """One request in the transcript of the session, made now. `tokens`: input, output, cache read, cache write."""
        path = self.transcript(session)
        path.parent.mkdir(parents=True, exist_ok=True)
        names = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        line = {"type": "assistant", "timestamp": stamp, "sessionId": session, "cwd": str(self.root), "version": "2.1.356",
                "message": {"id": f"m-{time.time_ns()}", "role": "assistant", "model": "claude-opus-5-6", "content": [],
                            "usage": dict(zip(names, tokens))}}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
        return path


def _extract_190(folder):
    """The sources of version 1.9.0 in `folder`. False when this clone does not have them."""
    done = subprocess.run(["git", "archive", V190], cwd=str(REPO), env=_clean_env(), stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=120)
    if done.returncode:
        return False
    with tarfile.open(fileobj=io.BytesIO(done.stdout)) as archive:
        archive.extractall(folder, filter="data")
    return True


@pytest.fixture(scope="session")
def v190(tmp_path_factory):
    folder = tmp_path_factory.mktemp("v190")
    if not _extract_190(folder):
        message = f"version 1.9.0 ({V190[:7]}) is not in this clone: git fetch --unshallow"
        pytest.fail(message) if os.environ.get("CI") else pytest.skip(message)
    return folder


def _new_project(root, template):
    """A project as /crew-init leaves it: one batch, one task, a history, everything in Git."""
    shutil.copytree(template, root)
    _write(root / "src" / "parser.py", "def parse(text):\n    return text\n")
    _write(root / "src" / "accentué.txt", "é\n")
    _write(root / "docs" / "guide.md", "# Guide\n")
    _write(root / "crew" / "TODO" / f"{TASK}.md", _task("Add a date parser", "Zone : `src/`"))
    _write(root / "crew" / "TODO" / "write-guide.md", _task("Write the user guide", "Zone : `docs/`"))
    _write(root / "crew" / "CLAUDE_BATCH.md", "# Batches\n\n## Batch parser · Parser\n\nZone : `src/`\n\n"
           f"1. `{TASK}.md`\n\n## Batch guide · Guide\n\nZone : `docs/`\n\n1. `write-guide.md`\n")
    _git(root, "init", "-q", "-b", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("core.autocrlf", "false")):
        _git(root, "config", key, value)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "start")


@pytest.fixture(scope="session")
def template_project(tmp_path_factory):
    root = tmp_path_factory.mktemp("template") / "project"
    _new_project(root, REPO / "template")
    return root


def _world(base, engine, project):
    world = World(base.resolve(), engine)
    shutil.copytree(project, world.root)
    return world


@pytest.fixture
def world(tmp_path, template_project):
    """The packaged engine on a new project."""
    return _world(tmp_path, REPO / "scripts", template_project)


def _close_files(checkout, slug, evidence=""):
    """What /crew-close-task writes: ticked actions, history entry, task file deleted."""
    history = checkout / "crew" / "CLAUDE_CONTEXT" / "HISTORY.md"
    history = history if history.exists() else history.with_name("HISTORIQUE.md")
    today = datetime.date.today().isoformat()
    _write(history, history.read_text(encoding="utf-8") + f"\n## {slug} — {today}\nWhat: done\n{evidence}Review: quick. no finding\n")
    (checkout / "crew" / "CURRENT_TASKS" / f"{slug}.md").unlink()


def _commit(checkout, message):
    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-q", "--allow-empty", "-m", message)


# --- the whole flow -------------------------------------------------------------------------------

def test_a_task_from_its_creation_to_the_report(world):
    _write(world.root / "crew" / "TODO" / "harden-parser.md", _task(
        "Harden the date parser", "Risk: R2", "Profile: backend", "Zone : `src/`"))
    batches = world.root / "crew" / "CLAUDE_BATCH.md"
    _write(batches, batches.read_text(encoding="utf-8").replace("1. `add-parser.md`", "1. `harden-parser.md`\n2. `add-parser.md`"))
    _commit(world.root, "new task")

    chosen = world.hook("next-task")
    assert (chosen["action"], chosen["task"]) == ("start", "harden-parser.md")
    started = world.hook("start", "harden-parser")
    assert started["ok"] and started["route"]["risk"] == "R2"
    tree = pathlib.Path(started["worktree"])
    assert (tree / "crew" / "CURRENT_TASKS" / "harden-parser.md").is_file() and world.locks() == {SESSION: ["harden-parser.md"]}
    assert world.tool("brief", "harden-parser") is None  # nothing known yet
    world.request((10, 20, 300, 40))

    # A checkpoint, then the code moves
    _write(tree / "src" / "parser.py", "def parse(text):\n    return text.strip()\n")
    notes = json.dumps({"next_action": "Refuse an empty text", "failed_approaches": ["A regular expression is too slow"]})
    assert world.tool("checkpoint", "save", "harden-parser", "--notes", "-", stdin=notes)["ok"]
    handed = world.tool("brief", "harden-parser", session="session-b")["checkpoint"]
    assert handed["freshness"] == "fresh" and handed["next_action"] == ["Refuse an empty text"]
    assert "src/parser.py" in handed["files"]
    _write(tree / "src" / "parser.py", "def parse(text):\n    return text.strip() or None\n")
    stale = world.tool("checkpoint", "show", "harden-parser")
    assert (stale["freshness"], stale["changed"]) == ("stale", ["src/parser.py"])
    assert "harden-parser" in world.event("PreCompact", trigger="auto").stdout
    renewed = world.tool("checkpoint", "show", "harden-parser")
    assert renewed["freshness"] == "fresh" and renewed["next_action"] == ["Refuse an empty text"]

    # R2: what is not proved is told, and does not block
    facts = world.hook("close", "harden-parser", "--phase", "pre", root=tree)
    assert (facts["risk"], facts["size"], facts["unticked"]) == ("R2", "standard", ["Write it", "Test it"])
    assert facts["evidence"]["missing"] and not facts["evidence"]["blocking"]
    # R4: refused until each criterion has its proof
    _write(tree / "src" / "auth" / "login.py", "def login(user):\n    return user\n")
    facts = world.hook("close", "harden-parser", "--phase", "pre", root=tree)
    assert (facts["risk"], facts["size"], facts["evidence"]["blocking"]) == ("R4", "deep", True)
    task = tree / "crew" / "CURRENT_TASKS" / "harden-parser.md"
    proofs = "".join(f"- {name}: PASS — `python -m pytest`, 12 passed\n" for name in facts["evidence"]["required"])
    _write(task, task.read_text(encoding="utf-8").replace("- [ ]", "- [x]") + "\n## Evidence\n" + proofs)
    facts = world.hook("close", "harden-parser", "--phase", "pre", root=tree)
    assert facts["unticked"] == facts["evidence"]["missing"] == [] and not facts["evidence"]["blocking"]
    assert facts["files_outside_zone"] == [] and facts["reviewer"] == "crew-mates:reviewer"

    # What was learnt, the closure, the merge
    learnt = json.dumps({"category": "root-cause", "body": "The date parser kept the spaces.", "sources": ["src/parser.py"],
                         "task": "harden-parser"})
    _commit(tree, "work")
    entry = world.tool("knowledge", "add", "-", root=tree, stdin=learnt)
    assert pathlib.Path(entry["path"]).parent == tree / "crew" / "KNOWLEDGE"
    _close_files(tree, "harden-parser")
    _commit(tree, "close")
    assert world.event("Stop").stdout == ""
    merged = world.hook("close", "harden-parser", "--phase", "post")
    assert merged["ok"] and merged["integrated"] and not tree.exists()
    assert "strip() or None" in (world.root / "src" / "parser.py").read_text(encoding="utf-8")

    world.event("Stop")  # the lock of a task tracked by Git goes with the merge: until then, the main checkout still has the task
    assert world.locks() == {}

    # The next task gets the finding, the report gets the figures
    world.hook("start", TASK, session="session-b")
    known = world.tool("brief", TASK, session="session-b")["knowledge"]
    assert [(k["id"], k["state"]) for k in known] == [(entry["id"], "fresh")]
    report = world.tool("efficiency", "task", "harden-parser")
    assert report["state"] == "ok" and "harden-parser" in report["report"]
    done = report["tasks"][0]
    assert (done["task"], done["state"]) == ("harden-parser", "closed")
    assert {k: v["value"] for k, v in done["models"][0]["tokens"].items()} == {
        "input": 10, "output": 20, "cache_read": 300, "cache_write": 40}


# --- two sessions ---------------------------------------------------------------------------------

def test_two_sessions_at_once(world):
    # Four sessions want the same two tasks: one winner each, and the losers leave nothing behind
    wanted = {"session-a": TASK, "session-b": "write-guide", "session-c": TASK, "session-d": "write-guide"}
    started = world.together(*((session, "crew_hook.py", "start", task) for session, task in wanted.items()))
    won = [session for session, done in zip(wanted, started) if done.returncode == 0]
    winners = {wanted[session]: session for session in won}
    assert sorted(winners) == [TASK, "write-guide"] and len(won) == 2, started
    assert world.locks() == {session: [f"{task}.md"] for task, session in winners.items()}
    mine, other = winners[TASK], winners["write-guide"]

    # Store, checkpoints and heavy lock, all at the same time
    log = world.base / "heavy.log"
    script = ("import sys, time\nwith open(sys.argv[1], 'a') as f: f.write('begin ' + sys.argv[2] + '\\n')\ntime.sleep(0.5)\n"
              "with open(sys.argv[1], 'a') as f: f.write('end ' + sys.argv[2] + '\\n')\nsys.exit(int(sys.argv[3]))")
    heavy = ("crew_tools.py", "heavy", "run", "--", sys.executable, "-c", script, log)
    one, two, *writes = world.together(
        (mine, *heavy, "one", "0"), (other, *heavy, "two", "3"),
        *((session, "crew_tools.py", "checkpoint", "save", task) for task, session in winners.items()),
        *((session, "crew_tools.py", "telemetry", "import") for session in won))
    assert all(done.returncode == 0 and json.loads(done.stdout)["ok"] for done in writes), writes
    assert [one.returncode, two.returncode] == [0, 3]
    lines = log.read_text().split("\n")
    assert [line.split()[0] for line in lines if line] == ["begin", "end", "begin", "end"]

    spans = world.tool("events", "intervals")["intervals"]
    assert sorted((s["task"], s["session"], s["state"]) for s in spans) == sorted((t, s, "open") for t, s in winners.items())
    assert all(world.tool("checkpoint", "show", task)["freshness"] == "fresh" for task in winners)

    # Each session is kept out of the other's zone, with every tool, and free in its own
    guide, parser = str(world.root / "docs" / "guide.md"), str(world.root / "src" / "parser.py")
    assert world.event("PreToolUse", mine, tool_name="Edit", tool_input={"file_path": guide}).returncode == 2
    assert world.event("PreToolUse", mine, tool_name="Bash", tool_input={"command": "rm docs/guide.md"}).returncode == 2
    assert world.event("PreToolUse", mine, tool_name="Edit", tool_input={"file_path": parser}).returncode == 0
    for session in winners.values():
        assert world.event("SessionEnd", session).returncode == 0
    assert world.locks() == {}
    assert {s["state"] for s in world.tool("events", "intervals")["intervals"]} == {"paused"}


def test_a_command_that_only_quotes_the_resume_marker_claims_nothing(world):
    _must(world.event("PreToolUse", tool_name="Bash", tool_input={"command": "grep -rn 'crew-resume:ghost.md' src"}))
    assert world.locks() == {} and world.tool("events", "intervals")["intervals"] == []


# --- upgrade from 1.9.0 ---------------------------------------------------------------------------

DOCUMENTS = ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "PRODUCT.md", "SECURITY.md", "check_placeholders.py")


def _user_data(root):
    """{path: bytes} of everything in crew/ that belongs to the user, of the code, and of the files at the root."""
    files = [p for folder in ("crew", "src", "docs") for p in (root / folder).rglob("*") if p.is_file()]
    files += [p for p in root.iterdir() if p.is_file()]
    return {rel: p.read_bytes() for p in files if not ENGINE_DATA.fullmatch(rel := p.relative_to(root).as_posix())}


FRENCH = {"HISTORY.md": "HISTORIQUE.md", "LIFECYCLE.md": "CYCLE_DE_VIE.md"}


def _make_french(root):
    context = root / "crew" / "CLAUDE_CONTEXT"
    for name, former in FRENCH.items():
        (context / name).rename(context / former)
    policy = context / "TESTS_POLICY.md"
    _write(policy, policy.read_text(encoding="utf-8").replace("Level: light", "Niveau : complet").replace("Risky zones: (none filled in)", "Zones risquées : parser"))
    batches = root / "crew" / "CLAUDE_BATCH.md"
    # Windows line endings too: an update may not normalize them
    batches.write_bytes((batches.read_text(encoding="utf-8") + "\n## À classer\n\n- `idée.md`\n").replace("\n", "\r\n").encode("utf-8"))


@pytest.mark.parametrize("layout", ["plugin", "manual clone", "french names"])
def test_upgrade_of_a_project_made_by_1_9_0(tmp_path, v190, layout):
    base = tmp_path.resolve()
    clone = layout != "plugin"
    old = World(base, v190 / "scripts")
    _new_project(old.root, v190 / "template")
    if clone:  # the engine, the skills and the personas are copied in the project
        for rel in ("crew/crew_hook.py", "crew/spec_to_task_hook.py", ".claude/skills", ".claude/agents"):
            source, target = v190 / rel, old.root / rel
            shutil.copytree(source, target) if source.is_dir() else shutil.copyfile(source, target)
        old.engine = old.root / "crew"
    if layout == "french names":
        _make_french(old.root)
    _commit(old.root, "1.9.0")

    # Work done by 1.9.0: a task started and a turn finished, another one closed
    tree = pathlib.Path(old.hook("start", TASK)["worktree"])
    assert old.hook("start", "write-guide", session="session-b")["ok"]
    old.event("Stop")
    if clone:
        _must(_run([sys.executable, v190 / "scripts" / "crew_update.py", "--project", old.root, "--seed", "--source-version", "1.9.0"],
                   old.root, old.env))
    before, locks = _user_data(old.root), old.locks()
    assert len(before) > 10 and len(locks) == 2

    done = _run([sys.executable, REPO / "scripts" / "crew_update.py", "--project", old.root, "--source", REPO, "--apply",
                 "--source-version", VERSION], old.root, old.env)
    assert done.returncode == 0, done.stderr
    after = _user_data(old.root)
    assert set(after) == set(before)
    assert [rel for rel in before if after[rel] != before[rel]] == []

    new = World(base, old.root / "crew" if clone else REPO / "scripts")
    if clone:
        assert (old.root / "crew" / "crew_hook.py").read_bytes() == (REPO / "crew" / "crew_hook.py").read_bytes()
        assert (old.root / "crew" / "crewlib" / "profiles" / "backend.md").is_file()
        lifecycle = "CYCLE_DE_VIE.md" if layout == "french names" else "LIFECYCLE.md"
        assert [p.name for p in (old.root / "crew" / "CLAUDE_CONTEXT").glob("*CYCLE*")] == [lifecycle]
    # The new engine takes over the locks, the worktree and the task, then closes it
    assert new.locks() == locks
    resumed = new.hook("start", TASK)
    assert resumed["ok"] and resumed["worktree_reused"] and pathlib.Path(resumed["worktree"]) == tree
    refused = new.hook("start", TASK, session="session-c")
    assert not refused["ok"]
    _write(tree / "src" / "parser.py", "parse = str.strip\n")
    facts = new.hook("close", TASK, "--phase", "pre", root=tree)
    assert facts["risk"] == ("R3" if layout == "french names" else "R1")  # `Zones risquées : parser` is still read
    _close_files(tree, TASK)
    _commit(tree, "work")
    assert new.hook("close", TASK, "--phase", "post")["integrated"]
    new.event("Stop")
    assert new.locks() == {"session-b": ["write-guide.md"]}
    assert new.tool("events", "intervals")["ok"]

    # The way back: 1.9.0 still works on what the new engine wrote, and its own update leaves the documents alone
    back = World(base, v190 / "scripts")
    assert back.hook("start", "write-guide", session="session-b")["ok"]
    assert back.event("Stop", "session-b").stdout == "" and back.locks() == {"session-b": ["write-guide.md"]}
    _must(_run(back.command("crew_update.py", "--project", back.root, "--source", v190, "--apply"), back.root, back.env))
    assert [name for name in DOCUMENTS if (old.root / name).read_bytes() != before[name]] == []


def test_going_back_to_1_9_0_with_v2_data(world, v190):
    """The rollback of docs/reference.md: purge, then 1.9.0 on a project that holds the optional lines and folders of V2."""
    optional = ["Zone : `docs/`", "Risk: R3 · Profile: docs", "Context: `src/parser.py`", "", "## Evidence", "- tests-pass: PASS — 3 passed"]
    _write(world.root / "crew" / "TODO" / "write-guide.md", _task("Write the user guide", *optional))
    settings = world.root / "crew" / "CLAUDE_CONTEXT" / "CREW_CONFIG.md"
    text = settings.read_text(encoding="utf-8")
    assert "review_floor : quick" in text and "telemetry : on" in text
    _write(settings, text.replace("review_floor : quick", "review_floor : standard"))
    entry = {"category": "rule", "body": "Dates are in UTC.", "sources": ["src/parser.py"]}
    assert world.tool("knowledge", "add", "-", stdin=json.dumps(entry))["ok"]
    _commit(world.root, "V2 data")
    tree = pathlib.Path(world.hook("start", TASK)["worktree"])
    assert world.tool("checkpoint", "save", TASK)["ok"]
    _close_files(tree, TASK, "Implementation: complete\nVerification: 3 passed\n")
    _commit(tree, "work")
    assert world.hook("close", TASK, "--phase", "post")["integrated"]
    world.event("Stop")
    assert world.tool("store", "purge", "--yes")["ok"] and not (world.root / "crew" / ".local").exists()
    before = _user_data(world.root)
    assert any("KNOWLEDGE/" in rel for rel in before)

    back = World(world.base, v190 / "scripts")
    assert back.hook("next-task")["task"] == "write-guide.md"
    assert back.hook("lint")["errors"] == []
    started = back.hook("start", "write-guide", session="session-b")
    assert started["ok"]
    tree = pathlib.Path(started["worktree"])
    task = tree / "crew" / "CURRENT_TASKS" / "write-guide.md"
    assert task.read_text(encoding="utf-8") == _task("Write the user guide", *optional)
    facts = back.hook("close", "write-guide", "--phase", "pre", session="session-b", root=tree)
    assert facts["size"] == "quick" and "risk" not in facts and "evidence" not in facts  # `Risk: R3` says nothing to 1.9.0
    _close_files(tree, "write-guide")
    _commit(tree, "guide")
    assert back.hook("close", "write-guide", "--phase", "post", session="session-b")["integrated"]
    assert back.event("Stop", "session-b").returncode == 0 and back.locks() == {}
    after = _user_data(world.root)
    history = after["crew/CLAUDE_CONTEXT/HISTORY.md"].decode("utf-8")
    assert f"## {TASK} — " in history and "Verification: 3 passed" in history and "## write-guide — " in history
    assert [rel for rel in before if "KNOWLEDGE/" in rel and after.get(rel) != before[rel]] == []


def test_an_update_after_seeding_keeps_the_documents_of_the_project(world):
    texts = {name: f"# My project\nMy own {name}\n" for name in DOCUMENTS}
    for name, text in texts.items():
        _write(world.root / name, text)
    for step in (["--seed"], ["--source", REPO, "--apply"]):
        _must(_run(world.command("crew_update.py", "--project", world.root, "--source-version", VERSION, *step), world.root, world.env))
    assert {name: (world.root / name).read_text(encoding="utf-8") for name in DOCUMENTS} == texts


# --- degraded modes -------------------------------------------------------------------------------

def _plain(value, world):
    """`value` without what changes from one run to the next: folders, commits and times."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = text.replace(world.base.as_posix(), "<base>").replace(json.dumps(str(world.base), ensure_ascii=False)[1:-1], "<base>")
    text = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+", "<time>", text)
    return json.loads(re.sub(r"\b[0-9a-f]{40}\b", "<commit>", text))


def _lifecycle(world):
    """Start, work, closure and merge of a task: what each step answered, and what is left on the disk."""
    seen = {}
    seen["session start"] = world.event("SessionStart", source="startup").returncode
    seen["next"] = world.hook("next-task")
    seen["start"] = started = world.hook("start", TASK)
    seen["locks"] = world.locks()
    seen["refused"] = world.hook("start", TASK, session="session-b")
    guard = world.event("PreToolUse", "session-b", tool_name="Edit", tool_input={"file_path": str(world.root / "src" / "parser.py")})
    seen["guard"] = [guard.returncode, guard.stdout, guard.stderr]
    here = world.root
    if started and started["ok"]:
        here = pathlib.Path(started["worktree"])
    else:  # by hand, as without the engine
        os.replace(here / "crew" / "TODO" / f"{TASK}.md", here / "crew" / "CURRENT_TASKS" / f"{TASK}.md")
    _write(here / "src" / "parser.py", "parse = str.strip\n")
    seen["pre"] = world.hook("close", TASK, "--phase", "pre", root=here)
    _close_files(here, TASK)
    if here != world.root:
        _commit(here, "work")
    stop = world.event("Stop")
    seen["stop"] = [stop.returncode, stop.stdout, stop.stderr]
    seen["post"] = world.hook("close", TASK, "--phase", "post")
    world.event("Stop")
    seen["locks after"] = world.locks()  # before SessionEnd, which releases whatever is left
    seen["session end"] = world.event("SessionEnd").returncode
    seen["codes"] = list(world.codes)
    seen["code"] = (world.root / "src" / "parser.py").read_text(encoding="utf-8")
    seen["batch"] = (world.root / "crew" / "CLAUDE_BATCH.md").read_text(encoding="utf-8")
    seen["files"] = sorted(rel for p in (world.root / "crew").rglob("*") if p.is_file()
                           and not (rel := p.relative_to(world.root).as_posix()).startswith("crew/.local/"))
    return _plain(seen, world)


def _same_as_190(new, old):
    """The new answers hold everything 1.9.0 answered. Keys added since are allowed (common rule 9)."""
    for step, before in old.items():
        after = new[step]
        if isinstance(before, dict) and isinstance(after, dict) and not step.startswith("locks"):
            after = {k: v for k, v in after.items() if k in before}
        assert after == before, step


@pytest.fixture(scope="session")
def reference(tmp_path_factory, v190, template_project):
    """What 1.9.0 does with nothing missing."""
    return _lifecycle(_world(tmp_path_factory.mktemp("reference"), v190 / "scripts", template_project))


def _hide_git(world):
    empty = world.base / "empty"
    empty.mkdir()
    world.env = {k: v for k, v in world.env.items() if k.upper() != "PATH"} | {"PATH": str(empty)}


def _open_store(world):
    """The local store, as a former session left it."""
    assert world.tool("events", "intervals")["ok"]
    return world.root / "crew" / ".local" / "crew.db"


def test_the_flow_is_that_of_1_9_0_when_nothing_is_missing(world, reference):
    result = _lifecycle(world)
    _same_as_190(result, reference)
    assert result["guard"][0] == 2


def _drop_crewlib(world):
    """A manual clone updated by hand, without the package."""
    engine = world.base / "plugin" / "scripts"
    engine.mkdir(parents=True)
    for path in (REPO / "scripts").glob("*.py"):
        shutil.copyfile(path, engine / path.name)
    shutil.copytree(REPO / "agents", engine.parent / "agents")
    world.engine = engine


def test_without_crewlib(world, reference):
    _drop_crewlib(world)
    result = _lifecycle(world)
    _same_as_190(result, reference)
    assert result["start"]["route"] is None and result["pre"]["risk"] is None
    assert "size rules only" in result["pre"]["risk_reasons"][0]
    assert not (world.root / "crew" / ".local").exists()


def test_without_crewlib_the_guard_still_reads_shell_commands(world):
    _drop_crewlib(world)
    world.hook("start", TASK)
    world.hook("start", "write-guide", session="session-b")
    if world.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(world.root / "docs" / "guide.md")}).returncode != 2:
        raise RuntimeError("the zone is not locked")
    assert world.event("PreToolUse", tool_name="Bash", tool_input={"command": "rm docs/guide.md"}).returncode == 2


def test_corrupt_store(world, reference):
    path = _open_store(world)
    path.write_bytes(b"not a database " * 500)
    assert world.tool("store", "info")["state"] == "corrupt"
    assert any("corrupt" in p for p in world.tool("doctor")["problems"])
    _same_as_190(_lifecycle(world), reference)
    state = world.tool("store", "info")
    assert state["state"] == "ok" and len(state["set_aside"]) == 1  # repaired by the way, the damaged file is kept


def test_without_fts5(world, reference):
    """SQLite built without its search module: every process of the engine loads this file first."""
    _write(world.base / "no-fts5" / "sitecustomize.py", """\
import sqlite3
connect = sqlite3.connect
class Connection(sqlite3.Connection):
    def execute(self, sql, *args):
        if "fts5" in sql.lower():
            raise sqlite3.OperationalError("no such module: fts5")
        return super().execute(sql, *args)
sqlite3.connect = lambda *args, **more: connect(*args, **{"factory": Connection, **more})
""")
    world.env["PYTHONPATH"] = str(world.base / "no-fts5")
    assert world.tool("doctor")["fts5"] is False
    assert "src/parser.py" in json.dumps(world.tool("context", TASK))
    _same_as_190(_lifecycle(world), reference)


def test_without_git(world, tmp_path_factory, v190, template_project):
    _hide_git(world)
    diagnosis = world.tool("doctor")
    assert diagnosis["git"] is None and any("Git not found" in p for p in diagnosis["problems"])
    result = _lifecycle(world)
    old_world = _world(tmp_path_factory.mktemp("old"), v190 / "scripts", template_project)
    _hide_git(old_world)
    old = _lifecycle(old_world)
    # 1.9.0 answered nothing to `start` and kept the lock, which then stopped the other session
    assert old["start"] is None and old["locks"] and old["guard"][0] == 2 and old["codes"][1:3] == [0, 1]
    assert not result["start"]["ok"] and result["refused"] == result["start"]
    assert result["locks"] == {} and result["guard"] == [0, "", ""] and result["codes"] == [0, 1, 1, *old["codes"][3:]]
    _same_as_190(result, {step: seen for step, seen in old.items() if step not in ("start", "refused", "locks", "guard", "codes")})
    assert result["pre"]["reasons"] == ["no-git: diff unavailable, standard floor"]


def test_a_start_refused_for_want_of_git_says_so_and_keeps_no_lock(world):
    _hide_git(world)
    answer = world.hook("start", TASK)
    assert not answer["ok"] and "Git not found: install it or add it to PATH" in answer["reason"]
    assert world.locks() == {} and world.codes == [1]
    assert (world.root / "crew" / "TODO" / f"{TASK}.md").is_file()


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can write anywhere")
def test_read_only_local_folder(world, reference):
    """Windows has no read-only folder: there, its files are."""
    folder = _open_store(world).parent
    paths = [*folder.iterdir(), folder]
    for path in paths:
        path.chmod(0o555 if path.is_dir() else 0o444)
    try:
        _same_as_190(_lifecycle(world), reference)
        report = world.tool("efficiency")
        assert report["state"] == "unavailable" and "readonly" in report["report"].replace("read-only", "readonly")
        assert world.tool("store", "info")["tables"]["task_event"] == 0
    finally:
        for path in reversed(paths):
            path.chmod(0o755)


def test_unknown_transcript_format(world, reference):
    transcript = world.request((10, 20, 300, 40))
    line = {"kind": "assistant", "when": 1, "cwd": str(world.root), "sessionId": SESSION, "usage": {"in": 5}}
    transcript.write_text((json.dumps(line) + "\n") * 50 + "not json\n", encoding="utf-8")
    _same_as_190(_lifecycle(world), reference)
    report = world.tool("efficiency", "all")
    assert report["state"] in ("empty", "unavailable", "partial") and not report.get("tasks")
    assert world.tool("telemetry", "summary")["requests"] in (0, None)


def test_every_setting_off(world, reference):
    path = world.root / "crew" / "CLAUDE_CONTEXT" / "CREW_CONFIG.md"
    text = path.read_text(encoding="utf-8")
    text, count = re.subn(r"^telemetry : \w+$", "telemetry : off", text, flags=re.MULTILINE)  # `review_floor` has no off
    assert count == 1
    _write(path, f"{text}\noutput_digest : off\ncontext_manifest : off\n")  # lines of an older project, without effect
    _commit(world.root, "settings")
    world.request((10, 20, 300, 40))
    _same_as_190(_lifecycle(world), reference)
    doctor = world.tool("doctor")
    assert doctor["features"]["usage figures"] == "off" and doctor["problems"] == []
    assert {doctor["features"][k] for k in ("context manifest", "output digest")} == {"not in use (measured, not kept)"}
    assert world.tool("efficiency")["state"] == "off"
    tables = world.tool("store", "info")["tables"]
    assert not [name for name in tables if name.startswith("telemetry")]  # nothing was read


# --- uninstall ------------------------------------------------------------------------------------

def test_uninstall(world, reference):
    """The plugin is gone: what stays is plain text, and the purge removes everything V2 wrote outside Git."""
    entry = {"category": "rule", "body": "Dates are in UTC.", "sources": ["src/parser.py"]}
    assert world.tool("knowledge", "add", "-", stdin=json.dumps(entry))["ok"]
    _commit(world.root, "knowledge")
    world.request((10, 20, 300, 40))
    tree = pathlib.Path(world.hook("start", TASK)["worktree"])
    assert world.tool("checkpoint", "save", TASK)["ok"] and world.tool("efficiency")["ok"]
    _write(tree / "src" / "parser.py", "parse = str.strip\n")
    _close_files(tree, TASK)
    _commit(tree, "work")
    world.event("Stop")
    assert world.hook("close", TASK, "--phase", "post")["integrated"]
    refused = _run(world.command("crew_tools.py", "store", "purge"), world.root, world.environ())
    assert refused.returncode == 1 and (world.root / "crew" / ".local" / "crew.db").exists()
    assert world.tool("store", "purge", "--yes")["ok"]

    for path in (world.root / "crew").rglob("*"):
        if path.is_file():
            path.read_bytes().decode("utf-8")
            assert path.suffix in (".md", ".json", ".bat") or path.name.startswith("."), path
    # Outside Git, only the state files that 1.9.0 already kept there
    assert set(_git(world.root, "ls-files", "-o", "crew").splitlines()) <= set(reference["files"])
    assert not (world.home / ".crew-mates").exists()  # only `heavy run` writes in the home folder
    texts = [p.read_text(encoding="utf-8") for p in (world.root / "crew" / "KNOWLEDGE").glob("*.md")]
    assert len(texts) == 1 and "Dates are in UTC." in texts[0]


# --- the guard before each tool --------------------------------------------------------------------

def _guards(folder):
    """{tool: shell command} of the PreToolUse hooks of a version."""
    config = json.loads((folder / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    return {entry["matcher"]: entry["hooks"][0]["command"] for entry in config["hooks"]["PreToolUse"]}


def test_the_guard_costs_what_it_did_in_1_9_0(v190):
    """Same shell commands, which stop before Python when no other session works here: nothing to measure on a CI machine, whose
    times vary by more than the 10% allowed. The measure itself: `python scripts/dev/test_v2_e2e.py`."""
    guards = _guards(REPO)
    assert guards == _guards(v190)
    assert all(".gate_armed" in command.split("crew_hook.py")[0] for command in guards.values())


def _measure():
    runs = 20
    with tempfile.TemporaryDirectory(prefix="crew-e2e-", ignore_cleanup_errors=True) as tmp:
        base = pathlib.Path(tmp).resolve()
        if not _extract_190(base / "v190"):
            sys.exit(f"version 1.9.0 ({V190[:7]}) is not in this clone")
        _new_project(base / "template", REPO / "template")
        world = _world(base, REPO / "scripts", base / "template")
        shell = shutil.which("bash")
        calls = {"Edit": {"file_path": str(world.root / "src" / "parser.py")}, "Bash": {"command": "ls src"}}
        times = collections.defaultdict(list)
        for turn in range(runs + 1):
            for name, folder in (("1.9.0", base / "v190"), ("now", REPO))[::1 if turn % 2 else -1]:
                for tool, command in zip(("Edit", "Bash"), _guards(folder).values()):
                    payload = json.dumps({"session_id": SESSION, "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": calls[tool]})
                    env = {**world.environ(), "CLAUDE_PLUGIN_ROOT": str(folder)}
                    for kind, cmd in (("hook, no other session", [shell, "-c", command]),
                                      ("crew_hook.py itself", [sys.executable, folder / "scripts" / "crew_hook.py"])):
                        start = time.perf_counter()
                        done = _run(cmd, world.root, env, payload)
                        if turn:  # the first round only fills the caches
                            times[kind, tool, name].append(time.perf_counter() - start)
                        assert done.returncode == 0, done.stderr
        for kind, tool in dict.fromkeys(key[:2] for key in times):
            old, new = (statistics.median(times[kind, tool, name]) * 1000 for name in ("1.9.0", "now"))
            print(f"{kind}, {tool}: 1.9.0 {old:.1f} ms, now {new:.1f} ms ({(new / old - 1) * 100:+.1f}%), median of {runs}")


if __name__ == "__main__":
    _measure()
