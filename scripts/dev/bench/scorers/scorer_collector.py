# -*- coding: utf-8 -*-
"""Transcript collector: totals against the known ones, and the time of an import."""
import shutil

import traces
from crewlib import store, telemetry

COPIES = 6  # of every trace, for a measurable time


def _found(root):
    """The summary of a project, in the shape of `expected`."""
    got = telemetry.summary(root)
    if not got["ok"]:
        raise RuntimeError(got["error"])
    keys = ("calls", "errors", "output_chars")
    return {
        **{key: got[key] for key in ("requests", "sessions", "turns", "active_ms")}, **(got["tokens"] or {}),
        "compactions": got["compactions"]["count"],
        "agents": {name: entry["requests"] for name, entry in got["by_agent"].items()},
        "tools": {name: {key: entry[key] for key in keys} for name, entry in got["tools"].items()},
        "families": {name: entry["calls"] for tool in got["tools"].values() for name, entry in tool["families"].items()},
    }


def _import(root):
    done = telemetry.import_new(root)
    if not done["ok"] or done["unavailable"] or done["unreadable"]:
        raise RuntimeError(f"import: {done}")
    return done["added"]


def score(bench):
    results, specs = {}, bench.traces()
    for name, form, spec in specs:
        root = bench.project(f"{name}-{form}")
        traces.write(spec, form, root, bench.config, f"{name}-{form}")
        _import(root)
        known = {**traces.expected(spec, form), "added_by_a_second_import": 0}
        found = {**_found(root), "added_by_a_second_import": sum(_import(root).values())}
        results[f"{name}/{form}"] = bench.match(found, known)

    root = bench.project("volume")
    for name, form, spec in specs:
        for n in range(COPIES):
            traces.write(spec, form, root, bench.config, f"volume-{n}-{name}-{form}")

    added = []
    seconds = bench.time(lambda: added.append(_import(root)["requests"]), before=lambda: shutil.rmtree(store.local_dir(), ignore_errors=True))
    # Each run must have read everything: an import that skips some of it would look fast
    known = COPIES * sum(spec["expected"]["requests"] for _, _, spec in specs)
    results["import"] = {**bench.match({"requests_of_each_run": added}, {"requests_of_each_run": [known] * len(added)}), "time_s": seconds}
    return results
