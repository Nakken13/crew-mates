# -*- coding: utf-8 -*-
"""Loop detector: finds nothing in ordinary work, and finds a loop added to it."""
import traces

REQUIRES = "loops"
FAILING = {"prefix": 41000, "new": 100, "output": 50, "tools": [["Bash", {"command": "python -m pytest tests/test_loop.py -q"}, 900, True]]}


def score(bench):
    from crewlib import loops
    results = {}
    for name, form, spec in bench.traces():
        found = {}
        for case, steps in (("ordinary", []), ("with_a_loop", [{**FAILING, "session": "loop"}] * 3)):
            root = bench.project(f"{name}-{form}-{case}")
            traces.write({**spec, "steps": spec["steps"] + steps}, form, root, bench.config, f"{name}-{form}-{case}")
            got = loops.report(root)
            if not got["ok"]:
                raise RuntimeError(got["error"])
            found[case] = {rule: entry["loops"] for rule, entry in got["rules"].items() if entry["loops"]}
        results[f"{name}/{form}"] = bench.match(found, {"ordinary": {}, "with_a_loop": {"failing_command": 1}})
    return results
