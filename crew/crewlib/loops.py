# -*- coding: utf-8 -*-
"""Work that went round in circles, found after the fact (docs/v2/V2_TARGET_ARCHITECTURE.md, D11).

Rules, all within one session, from the rows collected by `telemetry`:
- failing_command: the same command fails 3 times in one conversation;
- repeated_read: the same range of a file, with the same content, is read 3 times in one conversation;
- restored_edit: an edit is undone or done again twice (x → y, y → x, x → y);
- full_suite: the same full test suite runs 3 times with the same outcome (a command that may also edit files is not judged);
- repeated_agent: the same subagent is asked the same thing twice.
A change in between starts the count again: a file, the branch, the environment, the outcome, and for a read a compaction.
A command that is not known to only read counts as a change, so loops are missed rather than invented. Not seen: what the
user, another session or a deleted subagent transcript changed meanwhile. The tokens of a loop are those of the requests that made its repeats, without
the work of a repeated subagent: a floor. Commands that watch something (`git status`, `gh run`) are listed apart.
Command: `loops [--since DATE] [--project DIR]`.
"""
import argparse
import collections
import pathlib

import crewlib
from crewlib import commands, telemetry

# Calls needed; for `restored_edit`, restorations
RULES = {"failing_command": 3, "repeated_read": 3, "restored_edit": 2, "full_suite": 3, "repeated_agent": 2}
POLLING_CALLS = 3
POLLING = {"curl", "docker compose", "docker logs", "docker ps", "gh pr", "gh run", "git fetch", "git status", "ls", "sleep", "tail"}
OTHER_CHECKOUT = ("EnterWorktree", "ExitWorktree")
MAX_LARGEST = 10
TRIGGER = {"share": 0.03, "sessions": 50, "projects": 2}  # of the parked task v2-live-loop-warnings

_figure = telemetry._figure


class _Finder:
    """Reads the calls in time order. A series is the calls of one signature since the last change."""

    def __init__(self):
        self.series, self.found = {}, []
        self.changed, self.moved, self.compacted, self.edited = {}, {}, {}, {}  # number of the last such call
        self.edits, self.content = {}, {}
        self.not_judged = collections.Counter()

    def _add(self, n, rule, call, key, since, outcome=None):
        """Add a call to its series, or start another one if something changed after call number `since`."""
        key = (rule, call.session, *key)
        last = self.series.get(key)
        if last is None or since > last["n"] or outcome != last["outcome"]:
            last = self.series[key] = {"rule": rule, "outcome": outcome, "calls": []}
            self.found.append(last)
        last["n"] = n
        last["calls"].append(call)

    def call(self, n, call):
        session = call.session
        changed = max(self.changed.get(session, -1), self.moved.get(session, -1))
        if call.tool in telemetry.SHELLS:
            self._command(n, call, changed)
        elif call.tool == "Read" and call.target_hash and call.output_hash and not call.error:
            since = max(self.moved.get(session, -1), self.edited.get((session, call.target_hash), -1), self.compacted.get((session, call.agent), -1))
            self._add(n, "repeated_read", call, (call.agent, call.input_hash, call.output_hash), since)
        elif call.tool in telemetry.AGENTS:
            # An agent that failed is rightly called again
            self._add(n, "repeated_agent", call, (call.input_hash,), n if call.error else changed, bool(call.error))
        elif call.tool in telemetry.WRITERS and not call.error:
            self._edit(n, call)
            self.changed[session] = self.edited[session, call.target_hash] = n
        elif call.tool in OTHER_CHECKOUT:
            self.moved[session] = n
        elif call.tool.startswith("mcp__"):  # nothing tells whether it writes
            self.changed[session] = n

    def _command(self, n, call, changed):
        same = (call.agent, call.cwd_hash, call.input_hash)
        if call.family in POLLING:
            self._add(n, "polling", call, same, changed)
        else:  # a success ends the series of failures
            self._add(n, "failing_command", call, same, changed, bool(call.error))
        if call.suite and call.changes == commands.READS:  # else it may edit files, then test them
            self._add(n, "full_suite", call, (call.suite,), changed, bool(call.error))
        elif call.suite or call.changes is None:
            self.not_judged["full_suite"] += 1
        self.not_judged["failing_command"] += call.changes is None
        # Recorded after its own series: a script that fails again is not explained by its own writes
        if call.changes == commands.MOVES:
            self.moved[call.session] = n
        elif call.changes != commands.READS:
            self.changed[call.session] = n

    def _edit(self, n, call):
        file, moved = (call.session, call.target_hash), self.moved.get(call.session, -1)
        before, after = call.before_hash, call.after_hash
        if call.tool == "Write":  # replaces the whole file, whose former content is known if it was written so too
            before = self.content.get(file)
        self.content[file] = after if call.tool == "Write" else None
        if after is None and call.tool in ("Edit", "Write"):  # the other tools are not followed
            self.not_judged["restored_edit"] += 1
        elif None not in (before, after) and before != after:
            pair = (*file, *sorted((before, after)))
            last, written = self.edits.get(pair, (-1, None))
            if last > moved and written == before:  # not the same change made in another place
                self._add(n, "restored_edit", call, pair[1:], moved)
            self.edits[pair] = n, after


def _repeats(series):
    """The calls that brought nothing new."""
    return series["calls"] if series["rule"] == "restored_edit" else series["calls"][1:]


def _distinct(found):
    """Number of loops, those whose repeats were all counted by another rule left out."""
    seen, count = set(), 0
    for series in sorted(found, key=lambda s: -len(s["calls"])):
        repeats = set(map(id, _repeats(series)))
        count += not repeats <= seen
        seen |= repeats
    return count


def _tokens(repeats, requests, calls_of):
    """Tokens of the requests that made these calls, each request being divided between its calls."""
    found = {id(call): call for call in repeats if call.request in requests}.values()
    return _figure(round(sum(requests[call.request] / calls_of[call.request] for call in found)), len(found), "heuristic") if repeats else \
        {"value": 0, "n": 0, "kind": "heuristic"}


def detect(requests, calls, moments):
    """Loops among the rows given by `telemetry.load`."""
    finder = _Finder()
    compactions = [(at, (session, agent)) for kind, at, _, session, agent in moments if kind == "compaction"]
    for n, call in enumerate(calls):
        while compactions and compactions[0][0] <= call.at:
            finder.compacted[compactions.pop(0)[1]] = n - 0.5
        finder.call(n, call)
    size = {r.id: telemetry._context(r) + r.output for r in requests}
    calls_of = collections.Counter(call.request for call in calls)

    def describe(found):
        repeats = [call for series in found for call in _repeats(series)]
        return {"loops": len(found), "calls": len(repeats), "sessions": len({call.session for call in repeats}),
                "tokens": _tokens(repeats, size, calls_of)}

    loops = {rule: [s for s in finder.found if s["rule"] == rule and len(s["calls"]) >= needed
                    and (rule != "failing_command" or s["outcome"])] for rule, needed in RULES.items()}
    rules, shells = {}, sum(call.tool in telemetry.SHELLS for call in calls)
    for rule, needed in RULES.items():
        skipped = finder.not_judged[rule]
        judged = {"restored_edit": sum(c.tool in telemetry.WRITERS and not c.error for c in calls),
                  "failing_command": shells, "full_suite": shells}.get(rule, 0) - skipped
        rules[rule] = {"state": "ok" if not skipped else "partial" if judged else "unavailable", "needed": needed, "not_judged": skipped,
                       **describe(loops[rule])}
    everything = [s for found in loops.values() for s in found]
    total, whole = describe(everything), sum(size.values())
    total["calls"] = len({id(call) for s in everything for call in _repeats(s)})
    total["loops"] = _figure(_distinct(everything), len(calls), "heuristic")
    total["not_judged"] = _figure(max(finder.not_judged.values(), default=0), len(calls))
    total["share"] = _figure(total["tokens"]["value"] / whole if whole else None, len(size), "heuristic")
    largest = sorted(everything, key=lambda s: -_tokens(_repeats(s), size, calls_of)["value"])[:MAX_LARGEST]
    return {"rules": rules, "total": total,
            "polling": describe([s for s in finder.found if s["rule"] == "polling" and len(s["calls"]) >= POLLING_CALLS]),
            "largest": [{"rule": s["rule"], "session": s["calls"][0].session, "agent": s["calls"][0].agent, "family": s["calls"][0].family,
                         "calls": len(s["calls"]), "first": telemetry._iso(s["calls"][0].at), "last": telemetry._iso(s["calls"][-1].at),
                         "tokens": _tokens(_repeats(s), size, calls_of)["value"]} for s in largest]}


def report(root, since=None):
    try:
        after = telemetry._since(since) if since else None
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    done = telemetry.import_new(root)
    if not done["ok"]:
        return done
    try:
        requests, calls, moments, _, unavailable = telemetry.load(root, after)
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    found, sessions = detect(requests, calls, moments), len({r.session for r in requests})
    partial = unavailable + len(done["unreadable"])
    reached = sessions >= TRIGGER["sessions"] and (found["total"]["share"]["value"] or 0) > TRIGGER["share"]
    return {"ok": True, "state": "empty" if not requests else "partial" if partial else "ok", "since": telemetry._iso(after), "sessions": sessions,
            "unread_transcripts": partial, **found, "trigger": {**TRIGGER, "reached_here": reached}}


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py loops")
    parser.add_argument("--since", help="YYYY-MM-DD or <n>d")
    parser.add_argument("--project", help="another project (default: this one, with its worktrees)")
    args = parser.parse_args(argv)
    if not telemetry._enabled():
        return {"ok": True, "state": "off"}
    return report(pathlib.Path(args.project or crewlib.main_root()), args.since)
