#!/usr/bin/env python3
"""Does the list of `crew_tools.py context` hold the files that past commits really changed?

For each past commit, the repository is rebuilt as it was just before (Git objects only: no checkout,
no store, nothing written). The task is the title of the commit and its first changed file; the answer
to find is its other changed files. The method and the decision are in docs/v2/context-recall.md.

Usage:
  python scripts/dev/eval_context_recall.py          # figures of both halves, decision, worst cases
  python scripts/dev/eval_context_recall.py --tune   # older half only: search for better weights
"""
import argparse
import collections
import concurrent.futures
import itertools
import os
import pathlib
import posixpath
import statistics
import sys
import types

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "crew"))
from crewlib import context, gitstate, index  # noqa: E402

LAST_COMMIT = "8f748c2991ba4bca1f46bd70eedeac63b7340170"  # fixed, else each new commit changes the figures
MAX_CASES = 100
MIN_CASES = 30
FILES = range(2, 21)
GO_RECALL = 0.6
GO_MARGIN = 0.15
MIRRORS = (("scripts/", "crew/"), ("skills/", ".claude/skills/"), ("agents/", ".claude/agents/"))
WORKERS = max(1, min(4, (os.cpu_count() or 2) // 2))
# Kinds of link that a title and one path can produce. The others keep their weight.
TUNED = ("partial", "symbol", "test", "import", "importer", "agents", "cochange", "words")
FACTORS = (0, 0.25, 0.5, 2, 4)
MIN_GAIN = 0.005  # mean recall; a smaller gain is noise on so few commits

# `truth`: files to find; `pairs`: result of `cochanges`, from the ancestors of the commit only.
Case = collections.namedtuple("Case", "commit title seed truth files blobs pairs")
Result = collections.namedtuple("Result", "case listed recall precision first")  # `first`: rank, None without any


# --- reading the past -------------------------------------------------------

def _source(path, known):
    """Source of a generated mirror, `path` itself for any other file."""
    for mirror, source in MIRRORS:
        if path.startswith(mirror) and source + path[len(mirror):] in known:
            return source + path[len(mirror):]
    return path


def _git(root, *args, stdin=None):
    r = gitstate._git(root, *args, stdin=stdin)
    if r is None or r.returncode:
        raise SystemExit(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip() if r else 'not run'}")
    return r.stdout


def _log(root, rev):
    """[(commit, parents, title)], newest first."""
    out = _git(root, "log", "--no-show-signature", "--topo-order", "--format=%H%x00%P%x00%s", "--end-of-options", rev)
    lines = (line.split("\0", 2) for line in out.decode("utf-8", "replace").split("\n") if line)
    return [(commit, parents.split(), title) for commit, parents, title in lines]


def _tree(root, commit):
    """{path: blob id} of a commit, without symlinks and submodules."""
    entries = (e.split(b"\t", 1) for e in _git(root, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0") if e)
    return {os.fsdecode(path): meta.split()[2].decode("ascii") for meta, path in entries if meta.startswith(b"100")}


def _contents(root, blobs):
    """{blob id: content}."""
    blobs, found, at = sorted(blobs), {}, 0
    out = _git(root, "cat-file", "--batch", stdin="".join(b + "\n" for b in blobs).encode("ascii")) if blobs else b""
    for blob in blobs:
        end = out.index(b"\n", at)
        size = int(out[at:end].split()[2])
        found[blob] = out[end + 1:end + 1 + size]
        at = end + size + 2
    return found


class _PastRoot:
    """What the resolver reads of a checkout (tsconfig.json), taken from the past instead."""

    def __init__(self, blobs, contents):
        self.blobs, self.contents = blobs, contents

    def __truediv__(self, path):
        return types.SimpleNamespace(read_text=self.contents[self.blobs[path]].decode)


def _is_config(path):
    return posixpath.basename(path) in ("tsconfig.json", "jsconfig.json")


def _parse(job):
    return index.parse(*job)


def _files(blobs, parsed, contents):
    """{path: index.File}, what `index.view` gives for a checkout."""
    paths = sorted(p for p in blobs if not index._sensitive(p))
    resolver, files = index._Resolver(_PastRoot(blobs, contents), set(paths)), {}
    for path in paths:
        language = index._language(path)
        note, symbols, targets = parsed[blobs[path], language] if language else (None, [], [])
        files[path] = index.File(language, note, symbols, [(t, resolver.resolve(t, path, language)) for t in targets])
    return files


def cases(root, rev=LAST_COMMIT, limit=MAX_CASES):
    """Usable commits of the history of `rev`, oldest first, at most the `limit` most recent."""
    log = _log(root, rev)
    parents = {commit: above for commit, above, _ in log}
    changed = index._read_commits(root, list(parents))
    # Mirrors are only known once the trees are read. The engine reads no path of a commit above MAX_COMMIT_FILES.
    wanted = [(c, above[0], title) for c, above, title in log if len(above) == 1 and len(changed.get(c, ())) >= FILES[0]]
    kept, found = _usable(root, wanted, changed), []
    while batch := list(itertools.islice(kept, limit - len(found))):  # generated files are left out by content
        found += _build(root, batch, parents, changed)
    return found[::-1]


def _usable(root, wanted, changed):
    """(commit, parent, title, files that existed, tree) of the usable commits, newest first."""
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:  # each one waits for Git
        for group in index._chunks(wanted, 4 * WORKERS):  # no tree is read once the sample is full
            for (commit, parent, title), blobs in zip(group, pool.map(lambda item: _tree(root, item[1]), group)):
                known = blobs.keys() | set(changed[commit])
                real = [p for p in changed[commit] if _source(p, known) == p
                        and not (p.startswith("crew/") and p.endswith("/INDEX.md"))]  # written by the hook
                old = [p for p in real if p in blobs]
                if len(real) in FILES and len(old) > 1:  # nothing can be found among files that do not exist yet
                    yield commit, parent, title, old, blobs


def _build(root, batch, parents, changed):
    sources = {(blob, index._language(p)) for *_, blobs in batch for p, blob in blobs.items()
               if index._language(p) and not index._sensitive(p)}
    configs = {blob for *_, blobs in batch for p, blob in blobs.items() if _is_config(p)}
    contents = _contents(root, {blob for blob, _ in sources} | configs)
    jobs = sorted(sources)
    data = [(language, contents[blob]) for blob, language in jobs]
    if len(jobs) < 50:
        parsed = dict(zip(jobs, map(_parse, data)))
    else:
        with concurrent.futures.ProcessPoolExecutor(WORKERS) as pool:
            parsed = dict(zip(jobs, pool.map(_parse, data, chunksize=8)))
    built = []
    for commit, parent, title, real, blobs in batch:
        files = _files(blobs, parsed, contents)
        real = [p for p in real if files[p].note != "generated"]
        if len(real) > 1:
            built.append(Case(commit, title, real[0], frozenset(real[1:]), files, blobs,
                              _cochanges(parent, parents, changed, files)))
    return built


def _cochanges(commit, parents, changed, files):
    """What `index.cochanges` gives when HEAD is `commit`: nothing of what comes after."""
    past, queue = {commit}, collections.deque([commit])
    while queue:
        for above in parents[queue.popleft()]:
            if above not in past:
                past.add(above)
                queue.append(above)
    pairs = collections.Counter()
    for one in itertools.islice((c for c in parents if c in past), index.MAX_COMMITS):  # newest first
        pairs.update(itertools.combinations(sorted(p for p in changed.get(one, ()) if p in files), 2))
    return dict(pairs)


# --- lists to compare -------------------------------------------------------

def _entries(paths, reason):
    return [context.Entry(p, False, [reason], "low", []) for p in paths]


def suggested(case):
    folders = {posixpath.dirname(p) for p in case.blobs}
    return context.manifest(f"{case.title}\n\n`{case.seed}`", case.files, case.pairs, blobs=case.blobs,
                            on_disk=lambda path: path in case.blobs or path.rstrip("/") in folders)


def same_folder(case):
    folder = posixpath.dirname(case.seed)
    return _entries([p for p in case.files if posixpath.dirname(p) == folder], "same folder")


def title_words(case, symbols=True):
    """Files whose path, or symbols, share words with the title, most words first."""
    words = context._words(case.title)
    common = {p: len(words & context._words(" ".join([p, *(s.name for s in f.symbols if symbols)])))
              for p, f in case.files.items()}
    return _entries(sorted((p for p in common if common[p]), key=lambda p: (-common[p], p)), "words of the title")


REFERENCES = {"same folder": same_folder, "title words": title_words}
# Shown but not used by the decision: added once the result was known.
METHODS = {"suggested files": suggested, **REFERENCES,
           "title words, paths only": lambda case: title_words(case, symbols=False)}


def listed(case, entries):
    """Paths that the command shows for these entries: mirrors as their source, without the file given."""
    text = context.render(entries)["text"]
    shown = (line.split(" | ")[0].removesuffix(" (new)") for line in text.split("\n")[:-1])
    return [p for p in dict.fromkeys(_source(p, case.blobs) for p in shown) if p != case.seed]


def measure(case, entries):
    paths = listed(case, entries)
    ranks = [rank for rank, path in enumerate(paths, 1) if path in case.truth]
    return Result(case, paths, len(ranks) / len(case.truth), len(ranks) / len(paths) if paths else 0.0,
                  ranks[0] if ranks else None)


def summary(results):
    """Median and mean recall, mean precision, median rank of the first useful file (a list without any
    counts as the worst), share of lists without any, mean length."""
    return {"median recall": statistics.median(r.recall for r in results),
            "mean recall": statistics.fmean(r.recall for r in results),
            "mean precision": statistics.fmean(r.precision for r in results),
            "median first": statistics.median(r.first or float("inf") for r in results),
            "none": sum(r.first is None for r in results) / len(results),
            "mean length": statistics.fmean(len(r.listed) for r in results)}


def halves(found):
    """(older, newer)"""
    return found[:len(found) // 2], found[len(found) // 2:]


def decide(total, newer):
    """`newer`: {method: summary} on the newer half."""
    if total < MIN_CASES:
        return "not conclusive"
    ours, best = newer["suggested files"]["median recall"], max(newer[r]["median recall"] for r in REFERENCES)
    return "go" if ours >= GO_RECALL and round(ours - best, 9) >= GO_MARGIN else "no-go"


# --- weights ----------------------------------------------------------------

_half = []  # cases of a worker process


def _start_worker(half):
    _half[:] = half


def _quality(weights, half=_half):
    """(mean recall, mean 1/rank of the first useful file) with these weights."""
    original = dict(context.WEIGHTS)
    context.WEIGHTS.update(weights)
    try:
        results = [measure(case, suggested(case)) for case in half]
    finally:
        context.WEIGHTS.update(original)
    return (statistics.fmean(r.recall for r in results), statistics.fmean(1 / r.first if r.first else 0 for r in results))


def tune(half, say=print):
    """Weights changed one at a time while the mean recall on `half` improves: {kind: points}."""
    if len(half) < 20:
        return _tune(lambda tries: [_quality(weights, half) for weights in tries], say)
    with concurrent.futures.ProcessPoolExecutor(WORKERS, initializer=_start_worker, initargs=(half,)) as pool:
        return _tune(lambda tries: list(pool.map(_quality, tries)), say)


def _tune(qualities, say):
    weights = {kind: context.WEIGHTS[kind] for kind in TUNED}
    best, = qualities([weights])
    say(f"start: mean recall {best[0]:.3f}, mean 1/rank {best[1]:.3f}")
    for _ in range(2):
        before = best
        for kind in TUNED:
            (points, confidence), current = context.WEIGHTS[kind], weights[kind][0]
            values = [v for v in dict.fromkeys(round(points * f) for f in (*FACTORS, 1)) if v != current]
            tries = [{**weights, kind: (value, confidence)} for value in values]
            found = qualities(tries)
            top = max(found)
            if top[0] >= best[0] + MIN_GAIN:
                best, weights = top, tries[found.index(top)]
                say(f"{kind}: {current} -> {weights[kind][0]}, mean recall {best[0]:.3f}, mean 1/rank {best[1]:.3f}")
        if best == before:
            break
    return {kind: weights[kind][0] for kind in TUNED if weights[kind] != context.WEIGHTS[kind]}


# --- report -----------------------------------------------------------------

def report(found):
    lines, older_newer = [f"{len(found)} commits"], halves(found)
    figures = {}
    for name, half in zip(("older", "newer"), older_newer):
        if not half:
            continue
        lines += ["", f"{name} half: {len(half)} commits, {half[0].commit[:7]} to {half[-1].commit[:7]}", "",
                  "| list | median recall | mean recall | mean precision | median first | none useful | mean length |",
                  "|---|---|---|---|---|---|---|"]
        results = {method: [measure(case, make(case)) for case in half] for method, make in METHODS.items()}
        figures[name] = {method: summary(r) for method, r in results.items()}
        for method, s in figures[name].items():
            lines.append(f"| {method} | {s['median recall']:.2f} | {s['mean recall']:.2f} | {s['mean precision']:.2f} | "
                         f"{s['median first']:g} | {s['none']:.0%} | {s['mean length']:.1f} |")
    lines += ["", "decision: " + decide(len(found), figures.get("newer"))]
    if found:
        lines += ["", "worst cases of the newer half:"]
        worst = sorted(results["suggested files"], key=lambda r: (r.recall, -len(r.case.truth), r.case.commit))[:5]
        for r in worst:
            lines += [f"- {r.case.commit[:7]} {r.case.title}", f"  recall {r.recall:.2f}, given {r.case.seed}",
                      "  missed: " + ", ".join(sorted(r.case.truth - set(r.listed)))]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rev", default=LAST_COMMIT, help="last commit that may be used (default: %(default)s)")
    parser.add_argument("--tune", action="store_true", help="search for better weights on the older half, print them")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    found = cases(REPO_ROOT, args.rev)
    print(f"weights to change: {tune(halves(found)[0]) or 'none'}" if args.tune else report(found))


if __name__ == "__main__":
    main()
