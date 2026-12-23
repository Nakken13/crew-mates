# -*- coding: utf-8 -*-
"""Cheap, read-only description of ONE checkout (docs/v2/V2_TARGET_ARCHITECTURE.md, D5).

A fixed number of Git commands, whatever the number of branches and worktrees. Paths are
relative to `root` (the project root by default, which may be below the Git root) and use `/`.
Never raises: without a usable Git checkout, `blobs()` is None and `snapshot()` has `ok: False`.
"""
import concurrent.futures
import os
import pathlib
import stat
import subprocess

import crewlib

TIMEOUT_SEC = 60
HASH_ATTEMPTS = 10
MAX_ARGUMENTS = 20000  # characters; Windows refuses a command line above 32767


def _git(cwd, *args, stdin=None):
    """CompletedProcess (bytes) of a git command, None when it could not run."""
    feed = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    env = {k: v for k, v in os.environ.items() if not k.endswith("_PATHSPECS")}  # they change what a path means
    try:  # optional locks off: a report never rewrites the index
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, timeout=TIMEOUT_SEC,
                              env={**env, "GIT_OPTIONAL_LOCKS": "0"}, **feed)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _out(cwd, *args):
    """stdout (bytes) of a git command, None on any failure."""
    r = _git(cwd, *args)
    return r.stdout if r is not None and r.returncode == 0 else None


def _location(root):
    """(Git root, path of `root` below it: `""` or `sub/dir/`), None outside a checkout."""
    out = _out(root, "rev-parse", "--show-toplevel", "--show-prefix")
    if out is None:
        return None
    top, prefix = os.fsdecode(out).split("\n")[:2]
    return (pathlib.Path(top), prefix) if top else None


def _is_file(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except (OSError, ValueError):
        return False


def _stdin_line(path):
    """`path` as `hash-object --stdin-paths` reads it: C-quoted when it could be misread."""
    raw = os.fsencode(path)
    if raw.startswith(b'"') or b"\n" in raw or b"\r" in raw:
        for char, escaped in ((b"\\", b"\\\\"), (b'"', b'\\"'), (b"\n", b"\\n"), (b"\r", b"\\r")):
            raw = raw.replace(char, escaped)
        raw = b'"' + raw + b'"'
    return raw + b"\n"


def _hash_files(top, paths):
    """{path: blob id} of working tree files, `paths` relative to `top`. A file that vanished
    or cannot be read is left out: Git stops there, the scan goes on with the following ones, a
    limited number of times (a broken filter fails on every file it covers)."""
    ids = {}
    for _ in range(HASH_ATTEMPTS):
        paths = [p for p in paths if _is_file(top / p)]
        if not paths:
            return ids
        r = _git(top, "hash-object", "--stdin-paths", stdin=b"".join(map(_stdin_line, paths)))
        if r is None:
            return ids
        done = r.stdout.decode("ascii", "replace").split()
        ids.update(zip(paths, done))
        if r.returncode == 0:
            return ids
        paths = paths[len(done) + 1:]
    return ids


def blobs(root=None, paths=None):
    """{path: blob id} of the files present in the checkout: ids of the index, then dirty and
    untracked non-ignored files hashed as Git would store them. Left out: submodules, symlinks
    changed since the index, files Git cannot hash. None when unavailable.
    `paths`: the only files wanted, which is faster (others may be returned too)."""
    root = pathlib.Path(root or crewlib.project_root())
    if paths is not None and not paths:
        return {}
    only = ["--", *paths] if paths and sum(map(len, paths)) + len(paths) < MAX_ARGUMENTS else []
    listing = (root, "--literal-pathspecs", "ls-files", "-z")
    with concurrent.futures.ThreadPoolExecutor(2) as pool:  # Git is slow to start on Windows
        where = pool.submit(_location, root)
        index = pool.submit(_out, *listing, "-s", "-t", *only)
        changed = _out(*listing, "-m", "-o", "--exclude-standard", *only)
        where, index = where.result(), index.result()
    if where is None or index is None or changed is None:
        return None
    top, prefix = where
    view, dirty = {}, {os.fsdecode(p) for p in changed.split(b"\0") if p}
    for entry in filter(None, index.split(b"\0")):
        meta, path = entry.split(b"\t", 1)
        tag, mode, blob, stage = meta.decode("ascii").split()
        path = os.fsdecode(path)
        if tag == "S":  # skip-worktree: usually not on disk (sparse checkout), else Git ignores its edits
            dirty.add(path)
        elif mode != "160000" and stage == "0":  # submodule commit; conflict: already in `dirty`
            view[path] = blob
    for path in dirty:
        view.pop(path, None)
    hashed = _hash_files(top, [prefix + p for p in sorted(dirty)])
    view.update((path[len(prefix):], blob) for path, blob in hashed.items())
    return view


def snapshot(root=None):
    """{ok, branch, head, dirty, worktree}: `branch` is None when HEAD is detached, `head` None
    before the first commit, `dirty` the sorted changed, staged, deleted and untracked paths.
    {ok: False, reason} when unavailable."""
    root = pathlib.Path(root or crewlib.project_root())
    where = _location(root)
    if where is None:
        return {"ok": False, "reason": f"not a usable Git checkout: {root}"}
    out = _out(root, "status", "--porcelain=v2", "--branch", "--no-renames", "--untracked-files=all", "-z", "--", ".")
    if out is None:
        return {"ok": False, "reason": f"git status failed in {root}"}
    top, prefix = where
    header, dirty = {}, set()
    for entry in filter(None, os.fsdecode(out).split("\0")):
        kind, rest = entry.split(" ", 1)
        if kind == "#":
            key, value = rest.split(" ", 1)
            header[key] = value
        else:  # fields before the path: ordinary 7, unmerged 9, untracked 0
            dirty.add(rest.split(" ", {"1": 7, "u": 9}.get(kind, 0))[-1][len(prefix):])
    branch, head = header.get("branch.head"), header.get("branch.oid")
    return {"ok": True, "branch": None if branch == "(detached)" else branch,
            "head": None if head == "(initial)" else head, "dirty": sorted(dirty), "worktree": str(top.resolve())}
