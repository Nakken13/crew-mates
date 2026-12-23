# Offline benchmark

Checks that an optimization saves something and loses nothing, without calling a model (`docs/v2/BASELINE_AND_BENCHMARK_PLAN.md`, § 3).

```bash
python scripts/dev/bench/run.py --compare docs/v2/baseline/bench.json
```

It prints JSON and exits 1 when a scorer fails, a quality score drops, a size or time gets more than 10% worse, or something in the
reference is no longer measured. What the reference does not have is listed as `new`. A time is the median of 5 runs and is only
compared under the same machine label (system, processor type and count, Python version; `--machine` sets another one). A
scorer with a worse time is measured once more and the lower time is kept; still, close heavy programs first, a machine that stays
busy can exceed 10% by itself. `--out FILE` writes a new reference: it never replaces a file, and writes nothing when a scorer fails.
CI runs the unit tests of this folder, not the benchmark.

## Add a scorer

One file, `scorers/scorer_<name>.py`, found by its name:

```python
REQUIRES = "risk"  # optional: module of crewlib; the scorer is skipped until it exists


def score(bench):
    from crewlib import risk
    results = {}
    for category, form, spec in bench.traces():  # form: "warm" or "cold"
        found = ...
        results[f"{category}/{form}"] = bench.match(found, {"level": "R2"})
    return results
```

`score` returns `{fixture: {"score": 0 to 1, "size": number, "time_s": number}}`; `size` and `time_s` are optional, other keys
(`wrong`) are only shown. `bench` gives:

- `match(found, known)`: share of the known values that were found, with the wrong ones;
- `time(action, before=...)`: median of 5 runs, `before` not counted;
- `project(name)`: an empty project folder; `work` and `config`: temporary folder and Claude Code folder of this scorer.

Each scorer runs in its own process, on a temporary project and store. An exception, an empty result or no answer after 120 s is a
failure, not a skip. Keep the whole benchmark under 60 s.

## Fixtures

`fixtures/<category>.json`: hand-written steps with their known totals (format: `traces.py`). No real conversation. Calculate
the totals from the steps, never by copying what the collector prints.

A recorded trace must first go through `python scripts/dev/bench/sanitize.py <in.jsonl> <out.jsonl>`, then be read by a person.
