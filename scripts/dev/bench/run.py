# -*- coding: utf-8 -*-
"""Offline benchmark of the engine: no model, no network (docs/v2/BASELINE_AND_BENCHMARK_PLAN.md, § 3).

`python scripts/dev/bench/run.py [--compare FILE] [--out FILE] [--machine LABEL]` prints JSON. Exit code 1 when a scorer fails,
or with `--compare` when a quality score drops or a size or time gets more than 10% worse; 2 for a wrong argument.
How to add a scorer: README.md.
"""
import argparse
import json
import math
import os
import pathlib
import platform
import re
import statistics
import subprocess
import sys
import tempfile
import time

BENCH = pathlib.Path(__file__).resolve().parent
CREW = BENCH.parents[2] / "crew"
FORMAT = 1
RUNS = 5
MAX_WORSE = 0.10
TIMEOUT = 120  # seconds, for one scorer: beyond that it hangs


# --- given to a scorer ------------------------------------------------------

class Bench:
    """What `score(bench)` receives. `work`: a temporary folder, also the project the engine believes it is in."""

    def __init__(self, folder, work):
        self.folder, self.work, self.config = folder, work, pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"])

    def traces(self):
        """[(category, "warm" or "cold", content of the fixture)]"""
        import traces
        return traces.load(self.folder / "fixtures")

    def project(self, name):
        """An empty project folder."""
        root = self.work / "projects" / name
        (root / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
        return root

    @staticmethod
    def match(found, known):
        """Result of a fixture: share of the `known` values that were found, and the wrong ones."""
        wrong = {key: {"expected": value, "found": found.get(key)} for key, value in known.items() if found.get(key) != value}
        return {"score": round(1 - len(wrong) / len(known), 4), **({"wrong": wrong} if wrong else {})}

    @staticmethod
    def time(action, before=lambda: None):
        """Median seconds of 5 runs of `action`; `before` runs ahead of each one and is not counted."""
        times = []
        for _ in range(RUNS):
            before()
            start = time.perf_counter()
            action()
            times.append(time.perf_counter() - start)
        return round(statistics.median(times), 4)


def _valid(fixtures):
    def number(value):
        return type(value) in (int, float) and math.isfinite(value) and value >= 0

    return isinstance(fixtures, dict) and bool(fixtures) and all(
        isinstance(name, str) and isinstance(f, dict) and number(f.get("score")) and f["score"] <= 1
        and all(number(f[key]) for key in ("size", "time_s") if key in f) for name, f in fixtures.items())


def _child(script, work, out):
    """Run one scorer, in a process of its own."""
    import importlib.util
    folder = script.parents[1]
    sys.path[:0] = [str(folder), str(CREW)]
    from crewlib import main_root
    if pathlib.Path(main_root()).resolve() != work.resolve():  # a scorer may delete the store
        raise RuntimeError(f"the engine works in {main_root()}, not the temporary project")
    # Read as text: a scorer whose engine module is not there yet may import it at its top
    required = _required(script)
    if required and importlib.util.find_spec(f"crewlib.{required}") is None:
        result = {"status": "skipped", "reason": f"crewlib has no module {required} yet"}
    else:
        spec = importlib.util.spec_from_file_location(script.stem, script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fixtures = module.score(Bench(folder, work))
        if not _valid(fixtures):
            raise ValueError(f"unexpected result: {str(fixtures)[:300]}")
        result = {"status": "ok", "fixtures": fixtures}
    out.write_text(json.dumps(result, allow_nan=False), encoding="utf-8")


def _required(script):
    """Value of the line `REQUIRES = "<module>"`, None without it."""
    found = re.search(r"""^REQUIRES = ["'](\w+)["']""", script.read_text(encoding="utf-8"), re.MULTILINE)
    return found and found[1]


# --- run --------------------------------------------------------------------

def _run(script):
    # The engine finds its project, its store and the transcripts through these variables: never the real ones
    with tempfile.TemporaryDirectory(prefix="crew-bench-", ignore_cleanup_errors=True) as tmp:
        tmp = pathlib.Path(tmp).resolve()
        work, out = tmp / "work", tmp / "result.json"
        (work / "crew" / "CLAUDE_CONTEXT").mkdir(parents=True)
        (work / ".git").mkdir()  # the engine looks for its project upwards, up to a repository: a real one may be above
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(work), "CLAUDE_CONFIG_DIR": str(work / "claude"), "PYTHONIOENCODING": "utf-8",
               "PYTHONDONTWRITEBYTECODE": "1", "GIT_CEILING_DIRECTORIES": str(tmp)}
        try:
            done = subprocess.run([sys.executable, str(BENCH / "run.py"), "--scorer", str(script), str(work), str(out)], env=env, cwd=work,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            return {"status": "failed", "error": f"no result after {TIMEOUT} s"}
        if done.returncode or not out.is_file():
            text = done.stdout.decode("utf-8", "replace").strip()
            return {"status": "failed", "error": text[-2000:] or f"no result, exit code {done.returncode}"}
        return json.loads(out.read_text(encoding="utf-8"))


def run_all(folder=BENCH, machine=None):
    """Result of every scorer, one after the other: together they would disturb the times."""
    scripts = sorted((folder / "scorers").glob("scorer_*.py"))
    label = machine or f"{platform.system()}-{platform.machine()}-{os.cpu_count()}cpu-py{sys.version_info[0]}.{sys.version_info[1]}"
    return {"format": FORMAT, "machine": label, "scorers": {s.stem.removeprefix("scorer_"): _run(s) for s in scripts}}


# --- comparison -------------------------------------------------------------

def _fixtures(result):
    return {(scorer, name): f for scorer, entry in result["scorers"].items() for name, f in entry.get("fixtures", {}).items()}


def _worse(after, before):
    return None not in (after, before) and after > before * (1 + MAX_WORSE) + 1e-9


def compare(now, reference):
    """{"problems": what got worse, "new": not in the reference, "notes": what was not compared}"""
    new, old = _fixtures(now), _fixtures(reference)
    same_machine = now["machine"] == reference["machine"]
    problems = []
    for (scorer, name), before in sorted(old.items()):
        after = new.get((scorer, name))
        if after is None:
            problems.append(f"{scorer}: {name}: no longer measured")
            continue
        if after["score"] < before["score"]:
            problems.append(f"{scorer}: {name}: score {before['score']} -> {after['score']}")
        for key in ("size", "time_s"):
            if before.get(key) is None or (key == "time_s" and not same_machine):
                continue
            if after.get(key) is None:
                problems.append(f"{scorer}: {name}: {key} no longer measured")
            elif _worse(after[key], before[key]):
                problems.append(f"{scorer}: {name}: {key} {before[key]} -> {after[key]}")
    notes = [] if same_machine else [f"times not compared: measured on {now['machine']}, reference on {reference['machine']}"]
    return {"problems": problems, "new": [f"{s}: {n}" for s, n in sorted(new.keys() - old.keys())], "notes": notes}


def _retry_times(result, reference, folder):
    """Measure once more the scorers with a worse time, and keep the lower one: the machine may have been busy."""
    if result["machine"] != reference["machine"]:
        return
    old = _fixtures(reference)
    slower = {scorer for (scorer, name), f in _fixtures(result).items() if _worse(f.get("time_s"), old.get((scorer, name), {}).get("time_s"))}
    for scorer in sorted(slower):
        again = _run(folder / "scorers" / f"scorer_{scorer}.py").get("fixtures", {})
        for name, f in result["scorers"][scorer]["fixtures"].items():
            if "time_s" in f and "time_s" in again.get(name, {}):
                f["time_s"] = min(f["time_s"], again[name]["time_s"])


def _reference(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("format") != FORMAT or not isinstance(data.get("scorers"), dict) or "machine" not in data:
        raise ValueError(f"{path} is not a result of this benchmark (format {FORMAT})")
    return data


def main(argv=None, folder=BENCH):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--compare", type=pathlib.Path, metavar="FILE", help="a former result")
    parser.add_argument("--out", type=pathlib.Path, metavar="FILE", help="also write the result to this file, never replaced")
    parser.add_argument("--machine", metavar="LABEL", help="name of this machine: times are only compared under the same one")
    args = parser.parse_args(argv)
    if args.out and args.out.exists():
        parser.error(f"{args.out} exists: a reference is never replaced, choose another name")
    if args.out and not args.out.resolve().parent.is_dir():
        parser.error(f"no such folder: {args.out.resolve().parent}")
    try:
        reference = _reference(args.compare) if args.compare else None
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    result = run_all(folder, args.machine)
    messages = [f"{name}: failed: {entry['error']}" for name, entry in result["scorers"].items() if entry["status"] == "failed"]
    failed = bool(messages)
    if reference:
        _retry_times(result, reference, folder)
    if args.out and failed:
        messages.append(f"{args.out} not written: a reference must be complete")
    elif args.out:
        with args.out.open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(result, indent=2) + "\n")
    if reference:
        result["compare"] = compare(result, reference)
        messages += result["compare"]["problems"]
    print(json.dumps(result, indent=2))
    for message in messages:
        print(message, file=sys.stderr)
    return 1 if messages else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--scorer"]:
        _child(*map(pathlib.Path, sys.argv[2:]))
    else:
        sys.exit(main())
