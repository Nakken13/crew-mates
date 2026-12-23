# -*- coding: utf-8 -*-
"""What a shell command runs, told from its text by known names: its family, what it may change, the full test suite it runs.

Used by `telemetry`, which stores these answers and never the command itself.
"""
import collections
import json
import re

_SEPARATOR_RE = re.compile(r"(&&|\|\||[;|\n])")
_ABSOLUTE_RE = re.compile(r"[\"']?(?:[/\\~$]|[A-Za-z]:)")
_ASSIGNMENT_RE = re.compile(r"\w+=\S*")
_SUBSHELL_RE = re.compile(r"^\s*(?:(?:\w+=)?\$?\(\s*)*")  # `(cd a`, `X=$(git status`
_PREFIXES = {"sudo", "time", "env", "command", "npx", "bunx", "exec", "nohup", "do", "then", "else", "elif", "if", "while", "until", "!", "{"}
_SETUP = set("""cd export set source pushd popd for done fi case esac [ [[ } true false exit return break continue wait unset trap shift
local""".split())
# A command outside these lists is stored as `other`: its name could say something private.
_PROGRAMS = set("""awk basename bash bun cargo cat chmod claude cmake cp curl cut date deno diff dirname docker dotnet du echo eslint
find gh git go gradle grep head jest jq kubectl ls make mkdir mv mvn mypy node npm perl pip playwright pnpm poetry powershell prettier printf
psql pwd pwsh py pytest python python3 rg rm ruby ruff sed sh sleep sort sqlite3 stat tail tar tee terraform test touch tr tsc
uniq uv vite vitest wc wget which xargs yarn""".split())
_SCRIPT_RUNNERS = ("npm", "pnpm", "yarn", "bun")  # `npm run lint` is a lint
_SUBCOMMANDS = {
    "git": set("""add am apply bisect blame branch checkout cherry-pick clean clone commit config diff fetch grep init log
ls-files merge mv pull push rebase remote reset restore rev-parse rm show stash status switch tag worktree""".split()),
    "gh": {"api", "issue", "pr", "release", "repo", "run", "workflow"},
    **dict.fromkeys(_SCRIPT_RUNNERS, {"add", "build", "ci", "install", "lint", "run", "start", "test"}),
    "cargo": {"build", "check", "clippy", "fmt", "run", "test"},
    "go": {"build", "mod", "run", "test", "vet"},
    "docker": {"build", "compose", "exec", "logs", "ps", "run"},
}
# Commands that run tests, a build or a linter
CHECKS = {"cmake", "eslint", "gradle", "jest", "make", "mvn", "mypy", "playwright", "prettier", "pytest", "ruff", "tsc", "vitest",
           "cargo build", "cargo check", "cargo clippy", "cargo fmt", "cargo test", "docker build", "go build", "go test", "go vet",
           *(f"{tool} {action}" for tool in _SCRIPT_RUNNERS for action in ("build", "lint", "test"))}
# May run some: only the name of the program is known
UNCLEAR = {"other", "bash", "bun", "deno", "docker", "docker compose", "docker exec", "docker run", "dotnet", "node", "npm", "perl", "pnpm", "poetry",
            "powershell", "pwsh", "py", "python", "python3", "ruby", "sh", "uv", "vite", "xargs", "yarn",
            *(f"{tool} run" for tool in (*_SCRIPT_RUNNERS, "cargo", "go"))}
_HEREDOC_RE = re.compile(r"<<-?[ \t]*(['\"]?)(\w++)\1(.*?)^[ \t]*\2[ \t]*$", re.DOTALL | re.MULTILINE)
_QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"")

# What a command may change: nothing, files, or the branch or environment
READS, WRITES, MOVES = 0, 1, 2
_READERS = {*"awk basename cat cut date diff dirname du echo find gh grep head jq ls printf pwd rg sed sleep sort stat tail tr uniq wc which".split(),
            "docker logs", "docker ps", *(f"git {action}" for action in "blame diff fetch grep log ls-files remote rev-parse show status".split()),
            *(CHECKS - {"cargo fmt", "docker build"})}
_MOVERS = {"pip", *(f"git {action}" for action in "am apply bisect checkout cherry-pick clean merge pull rebase reset restore stash switch".split()),
           *(f"{tool} {action}" for tool in _SCRIPT_RUNNERS for action in ("add", "ci", "install"))}
_WRITING_RE = re.compile(r"\s(?:--fix|--write|--?delete|-exec|-execdir|--(?:snapshot-)?update|--update-snapshots?)\b"
                         r"|\w:(?:fix|format|update|write)\b")
# Short options that write, for the programs that have them
_WRITING_OPTIONS = {"sed": re.compile(r"-[a-zA-Z]{0,9}i.*|--in-place.*"), "prettier": re.compile("-w"),
                    **dict.fromkeys(("jest", "playwright", "vitest", *(f"{tool} test" for tool in _SCRIPT_RUNNERS)), re.compile("-u"))}
_TARGETED = {"make", "gradle", "mvn"}  # what they do depends on the target
_USUAL_TARGETS = {"_", "all", "assemble", "build", "check", "clean", "compile", "lint", "package", "test", "tests", "verify"}
_REDIRECT_RE = re.compile(r">>?(?!&)\s*(?!/dev/null\b|\$null\b|NUL\b)[^\s>]", re.IGNORECASE)

# Full test suites: a run without a file, a name or another filter
_SUITES = {"pytest", "jest", "vitest", "playwright", "cargo test", "go test", "gradle", "mvn", *(f"{tool} test" for tool in _SCRIPT_RUNNERS)}
# Words after the name of a runner that do not choose tests
_NOT_FILTERS = {"vitest": {"run"}, "playwright": {"test"}, **dict.fromkeys(("gradle", "mvn"), {"check", "clean", "test", "verify"})}
_FILTERS = set("""-k -m -t -g -h -run --lf --last-failed --sw --stepwise --ignore --ignore-glob --deselect --grep --filter --project --testNamePattern
--testPathPattern --testPathPatterns --collect-only --co --help --version --list --lib --bin --bins --doc --example --examples --test --tests
--no-run --shard -Dtest""".split())


def _plain(command):
    """The command without the text given to it nor its quoted arguments, which are not commands; None when it is too long to be taken apart."""
    if len(command) >= 20_000 or command.count("<<") >= 100:
        return None
    plain = _HEREDOC_RE.sub(lambda m: m[3].split("\n")[0] + "\n", command.replace("\\\n", " "))
    return _QUOTED_RE.sub(lambda m: "_" if re.search(r"[\s;|&>]", m[0]) else m[0], plain)


def _words(part):
    """Words of one simple command, without what only introduces it."""
    words = _SUBSHELL_RE.sub("", part).rstrip(") \t\r").split()
    while words:
        if words[0] == "timeout":  # `timeout -k 5 110 pytest`
            words = words[1:]
            while words and re.fullmatch(r"-.*|[\d.]+[smhd]?", words[0]):
                words.pop(0)
        elif words[:2] in (["uv", "run"], ["poetry", "run"]) and len(words) > 2 and not words[2].startswith("-"):
            words = words[2:]
        elif words[0] in _PREFIXES or _ASSIGNMENT_RE.fullmatch(words[0]):
            words.pop(0)
        else:
            break
    return words


def _program(word):
    return re.split(r"[/\\]", word.strip("\"'"))[-1].lower().removesuffix(".exe")


def _name(words):
    """Name of one simple command, `other` when it is not a known one, None when it is only shell syntax or setup."""
    if not words or words[0] in _SETUP or words[0].startswith("#"):
        return None
    program = _program(words[0])
    if program in ("python", "python3", "py") and len(words) > 2 and words[1] == "-m" and words[2] in _PROGRAMS:
        return words[2]
    if program not in _PROGRAMS:
        return "other"
    known = _SUBCOMMANDS.get(program)
    if not known:
        return program
    subs = [w for w in (word.split(":")[0] for word in words[1:]) if w in known]
    if program in _SCRIPT_RUNNERS and subs[:1] == ["run"]:
        subs = subs[1:] or subs  # `npm run lint` is a lint
    return f"{program} {subs[0]}" if subs else program


def _queued(words):
    """The command given to the queue for heavy commands (`heavy.py CMD`, `crew_tools.py heavy run -- CMD`), None without it."""
    for n, word in enumerate(words[:3]):
        if word.endswith("heavy.py"):
            return words[n + 1:]
        if word.endswith("crew_tools.py") and words[n + 1:n + 3] == ["heavy", "run"] and "--" in words:
            return words[words.index("--") + 1:]
    return None


def _part_changes(words, name):
    """What one simple command may change, apart from a redirection."""
    if name in _MOVERS or name == "playwright" and "install" in words:
        return MOVES
    if name not in _READERS or _WRITING_RE.search(" ".join(words)) or name == "ruff" and "format" in words:
        return WRITES
    options = _WRITING_OPTIONS.get(name)
    if options and any(map(options.fullmatch, words)):
        return WRITES
    if name in _TARGETED and {w for w in words[1:] if not w.startswith("-") and "=" not in w and ">" not in w} - _USUAL_TARGETS:
        return WRITES
    return READS


def _suite(words, name):
    """Identity of the full test suite that one simple command runs, None when it is not one."""
    if name not in _SUITES:
        return None
    # After the name of the program: `python -m pytest`, `npm run test:unit`, `cargo test`
    runner = name.split()[-1]
    start = next((n for n, word in enumerate(words) if _program(word).split(":")[0] == runner), None)
    if start is None:
        return None
    given, skip = [], False
    for word in (word.strip("\"'") for word in words[start + 1:]):
        if skip or ">" in word:
            skip = word.endswith(">")
        elif not word.startswith("-"):
            given.append(word)
        elif word.split("=")[0] in _FILTERS or runner == "pytest" and re.match(r"-[km]\w", word):  # `-kname`
            return None
    if runner == "pytest":  # `_`: a quoted argument with a space
        targeted = any("::" in word or word.endswith(".py") or word == "_" for word in given)
    else:
        targeted = set(given) - _NOT_FILTERS.get(name, {".", "./..."})
    script = words[start] if name.split()[0] in _SCRIPT_RUNNERS else ""
    return None if targeted else [name, script, given]


# family: name of the first command that runs tests, a build or a linter (`pytest`), as its output is what a digest would shorten;
#   else of the first one that may do so (`python`, `other`), else of the first real command (`git status`).
#   A command given to the queue for heavy commands keeps the name of the queue's program.
# changes: READS, WRITES or MOVES; a command that is not known to only read counts as writing.
# suite: identity of the full test suite it runs, with its folder; None without one, or when an unknown script starts it.
# folder: where its first real command runs.
Reading = collections.namedtuple("Reading", "family changes suite folder")


def read(command, cwd=""):
    plain = _plain(command)
    if plain is None:
        return Reading("other", WRITES, None, json.dumps([cwd]))
    names, changes, suite, folders, folder, checked = [], READS, None, [cwd], None, False
    pieces = _SEPARATOR_RE.split(plain)
    for before, part in zip(["", *pieces[1::2]], pieces[::2]):
        words = _words(part)
        if words[:1] in (["cd"], ["pushd"]):
            folders = words[1:2] if _ABSOLUTE_RE.match("".join(words[1:2])) else folders + words[1:2]
        name = _name(words)
        if name is None:
            continue
        names.append(name)
        folder = folder or json.dumps(folders)
        queued = _queued(words)
        if queued is not None:
            words = _words(" ".join(queued))
            name = _name(words) or "other"
        checked = name in CHECKS or before == "|" and checked  # what follows in a pipe only handles its output
        if not (checked and words[0] == "tee"):
            changes = max(changes, _part_changes(words, name))
        if not checked and _REDIRECT_RE.search(part):  # the log of a test run or a build is not a change
            changes = max(changes, WRITES)
        found = None if suite else _suite(words, name)
        suite = json.dumps([folders, *found]) if found else suite
    # The first one of the best rank
    family = min(names, key=lambda n: 0 if n in CHECKS else 1 if n in UNCLEAR else 2, default="other")
    return Reading(family, changes, suite, folder or json.dumps(folders))


def family(command):
    return read(command).family
