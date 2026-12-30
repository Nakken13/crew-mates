# -*- coding: utf-8 -*-
"""Files that a Bash command changes, and the `mv` it runs, read from its text, for the batch gate of crew_hook.py.

Best effort, not a shell: what `rm`, `mv` and `cp` change and the targets of `>`, each read from the folder where the `cd`
before it lead. Text is not a command: quoted arguments, comments and heredocs are left out, except the script given to
`bash` and what `$(...)` runs. A path that only the shell knows (`$X/a`) is left out too. Not read: backticks, the body of
a function, a text piped to `bash`.
"""
import os
import re

import crewlib

_TOKEN_RE = re.compile(r"""
    (?P<join>\\\r?\n)
  | \\(?P<escaped>.)
  | '(?P<single>[^']*)'
  | \$'(?P<ansi>[^'\\]*(?:\\.[^'\\]*)*)'
  | (?P<quote>")
  | (?P<arithmetic>\$?\(\((?:[^()\n]|\([^()\n]*\))*\)\))
  | (?P<backticks>`[^`]*`)
  | (?P<open>\$\(|[<>]\(|\()
  | (?P<read><<<|<&|<(?!<))
  | <<(?P<tabs>-?)[ \t]*(?:'(?P<tag1>[^'\n]+)'|"(?P<tag2>[^"\n]+)"|\\?(?P<tag3>[^\s;&|()<>'"\\]+))
  | (?P<write>&>>?|>[>|&]?)
  | (?P<end>[;&|\n)])
  | (?P<space>[ \t\r]+)
  | (?P<plain>[^\s;&|()<>'"\\$`\#]+|.)
""", re.VERBOSE | re.DOTALL)
_IN_QUOTES_RE = re.compile(r"""
    (?P<quote>")
  | \\(?P<escaped>["\\$`\n])
  | (?P<arithmetic>\$\(\((?:[^()\n]|\([^()\n]*\))*\)\))
  | (?P<backticks>`[^`]*`)
  | (?P<open>\$\()
  | (?P<plain>[^"\\$`]+|.)
""", re.VERBOSE | re.DOTALL)
_COMMENT_RE = re.compile(r"[^\n]*")
_BEFORE = {"{", "!", "then", "do", "else", "elif", "if", "while", "until", "time"}
# What may come before the name of a program: other programs, each with its options that take a value
_PREFIXES = {
    **dict.fromkeys(("command", "exec", "nohup", "rtk", "setsid", "winpty"), ()),
    "env": ("-C", "-u"),
    "git": ("-C", "-c", "--git-dir", "--work-tree"),
    "nice": ("-n",),
    "stdbuf": ("-e", "-i", "-o"),
    "sudo": ("-g", "-u"),
    "timeout": ("-k", "-s"),
    "xargs": ("-I", "-L", "-P", "-d", "-n", "-s"),
}
_NOT_A_COMMAND_RE = re.compile(r"-.*|\w+=.*|\d+[smhd]?", re.DOTALL)
_SHELLS = {"bash", "sh", "zsh", "dash"}
_MAX_DEPTH = 10  # scripts within scripts


class _Level:
    """What is being read at one depth of `(...)`, `$(...)` and quotes."""

    def __init__(self, folder, previous):
        self.words, self.targets, self.word, self.redirected = [], [], None, None
        self.quoted, self.folder, self.previous = False, folder, previous

    def add(self, text):
        self.word = (self.word or "") + text

    def end_word(self):
        if self.word is not None:
            if self.redirected is None:
                self.words.append(self.word)
            elif self.redirected == ">" or self.redirected == ">&" and not re.fullmatch(r"\d+|-", self.word):
                self.targets.append(self.word)
            self.word = self.redirected = None

    def redirect(self, kind):
        if self.word is not None and self.word.isdigit():
            self.word = None  # the 2 of `2>`
        self.end_word()
        self.redirected = kind


def _native(path):
    """The path without `~`, with `/`, and as `A:/x` for the `/a/x` of Git Bash on Windows."""
    path = os.path.expanduser(path).replace("\\", "/")
    match = re.match(r"/([A-Za-z])(?=/|$)", path) if os.name == "nt" else None
    return f"{match[1]}:{path[2:] or '/'}" if match else path


def _go(folder, target):
    """Folder after `cd target`, None when only the shell knows it."""
    target = _native(target)
    if re.search(r"[$*?]", target) or folder is None and not os.path.isabs(target):
        return None
    return os.path.join(folder or "", target)


def _name(word):
    return re.split(r"[/\\]", word)[-1].removesuffix(".exe")


def _split_find(words):
    """The commands in a `find ... -exec rm {} ; -exec cp {} a ;`, or `words` alone."""
    parts = [[]]
    for word in words:
        if word in ("-exec", "-execdir", "-ok") or word in (";", "+") and len(parts) > 1:
            parts.append([])
        else:
            parts[-1].append(word)
    return parts


def _command(words, folder):
    """(program, arguments, folder) of a command, without what comes before the name of the program."""
    start, with_value = 0, ()
    while start < len(words):
        word = words[start]
        if word in with_value:
            if word == "-C":  # `git -C folder rm`
                folder = _go(folder, "".join(words[start + 1:start + 2]))
            start += 2
        elif _name(word) in _PREFIXES:
            with_value = _PREFIXES[_name(word)]
            start += 1
        elif word in _BEFORE or _NOT_A_COMMAND_RE.fullmatch(word):
            start += 1
        else:
            break
    return _name("".join(words[start:start + 1])), words[start + 1:], folder


def _changes(program, words, folder):
    """[(path, folder)] of what `rm`, `mv`, `cp` or a `>` changes."""
    if program == ">":
        return [(path, folder) for path in words]
    if program not in ("rm", "mv", "cp"):
        return []
    options = [w for w in words if w.startswith("-")]
    given = [w for w in words if not w.startswith("-")]
    into = [w.split("=", 1)[1] for w in options if w.startswith("--target-directory=")]
    into += [target for option, target in zip(words, words[1:]) if re.fullmatch(r"-[A-Za-z]*t|--target-directory", option)]
    paths = given + into if program != "cp" else into or given[-1:]  # `cp` only reads its sources
    return [(path, folder) for path in paths]


def _place(path, folder):
    """Where a changed path is, None when only the shell knows. In an unknown folder, a path with a `/` or a `.` is read from
    the root of the project, where most commands run; a bare name says too little."""
    if not path or path[0] in "${":
        return None
    path = _native(path)
    if folder is None:
        if not re.search(r"[/.]", path):
            return None
        folder = str(crewlib.project_root())
    return os.path.join(folder, path)


def _follow_cd(level):
    """Changes the folder of `level` if its command is a `cd`."""
    program, words, _ = _command(level.words, level.folder)
    if program not in ("cd", "pushd", "popd"):
        return
    target = next((w for w in words if w == "-" or not w.startswith("-")), "-" if program == "popd" else "~")
    new = level.previous if target == "-" else _go(level.folder, target)
    level.folder, level.previous = new, level.folder


def _scripts(words):
    """Commands given as text to another shell."""
    for n, word in enumerate(words):
        if _name(word) in _SHELLS:
            option = next((m for m in range(n + 1, len(words)) if re.fullmatch(r"-[a-z]*c", words[m])), None)
            return words[option + 1:option + 2] if option else []
    return [" ".join(words[1:])] if words[:1] == ["eval"] else []


def _runs_its_input(words, folder):
    """Whether this command runs the text that it is given (`bash <<EOF`), rather than `-c` or a file."""
    program, words, _ = _command(words, folder)
    if program not in _SHELLS:
        return False
    words = iter(words)
    for word in words:
        if re.fullmatch(r"-[A-Za-z]*s|/dev/stdin|/dev/fd/0", word):
            return True
        if re.fullmatch(r"[-+][A-Za-z]*[oO]|--(?:rc|init-)file", word):
            next(words, None)  # its value: `-o pipefail`
        elif re.fullmatch(r"-[A-Za-z]*c|[^-+].*", word, re.DOTALL):
            return False
    return True


def _scan(command, folder, depth=0):
    """Yields (program, arguments, folder) for each command that `command` runs, and each `>` as a program."""
    if depth > _MAX_DEPTH:
        return
    level, outer, heredocs, at = _Level(folder, folder), [], [], 0

    def end_command():
        level.end_word()
        level.redirected = None
        for words in _split_find(level.words):
            yield _command(words, level.folder)
        for target in level.targets:
            yield ">", [target], level.folder
        for script in _scripts(level.words):
            yield from _scan(script, level.folder, depth + 1)
        _follow_cd(level)
        level.words, level.targets = [], []

    while at < len(command):
        match = (_IN_QUOTES_RE if level.quoted else _TOKEN_RE).match(command, at)
        kind, text, at = match.lastgroup, match[0], match.end()
        if text == "#" and level.word is None and not level.quoted:
            at = _COMMENT_RE.match(command, at).end()
        elif kind in ("escaped", "single", "ansi", "plain"):
            level.add(match[kind])
        elif kind == "quote":
            level.quoted = not level.quoted
            level.add("")
        elif kind in ("arithmetic", "backticks"):
            level.add("$")
        elif kind == "open":
            if text == "(":
                level.end_word()
            else:
                level.add("$")
            outer.append(level)
            level = _Level(level.folder, level.previous)
        elif kind in ("read", "write"):
            level.redirect("<" if kind == "read" else ">&" if text == ">&" else ">")
        elif kind and kind.startswith("tag"):
            level.redirect(None)
            heredocs.append((match["tabs"], match[kind], level.folder, _runs_its_input(level.words, level.folder)))
        elif kind == "space":
            level.end_word()
        elif kind == "end":
            yield from end_command()
            if text == ")" and outer:
                level = outer.pop()
            elif text == "\n":
                for tabs, tag, start, script in heredocs:
                    last = re.compile(rf"^{'	*' if tabs else ''}{re.escape(tag)}\r?$", re.MULTILINE).search(command, at)
                    if script:
                        yield from _scan(command[at:last.start() if last else None], start, depth + 1)
                    at = last.end() if last else len(command)
                heredocs = []
    while True:
        yield from end_command()
        if not outer:
            return
        level = outer.pop()


def changed_paths(command):
    """Paths that `command` changes, without repeats. A relative one starts from the folder where the command is run."""
    changes = (change for run in _scan(command, "") for change in _changes(*run))
    return [path for path in dict.fromkeys(_place(*change) for change in changes) if path]


def moves(command):
    """Arguments of each `mv` or `git mv` that `command` runs, as written: a variable keeps its name."""
    return [arguments for program, arguments, _ in _scan(command, "") if program == "mv"]
