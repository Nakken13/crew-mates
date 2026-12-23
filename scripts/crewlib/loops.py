# -*- coding: utf-8 -*-
"""Work that went round in circles, found after the fact (docs/v2/V2_TARGET_ARCHITECTURE.md, D11).

Rules, all within one session, from the rows collected by `telemetry`:
- failing_command: the same command fails 3 times in one conversation;
- repeated_read: the same range of a file, with the same content, is read 3 times in one conversation;
- restored_edit: an edit is undone twice (x → y, y → x, x → y, y → x); once is how one checks that a test can fail;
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

# Calls needed; for `restored_edit`, those that go back to an earlier text
RULES = {"failing_command": 3, "repeated_read": 3, "restored_edit": 3, "full_suite": 3, "repeated_agent": 2}
POLLING_CALLS = 3
POLLING = {"curl", "docker compose", "docker logs", "docker ps", "gh pr", "gh run", "git fetch", "git status", "ls", "sleep", "tail"}
OTHER_CHECKOUT = ("EnterWorktree", "ExitWorktree")
MAX_LARGEST = 10
TRIGGER = {"share": 0.03, "sessions": 50, "projects": 2}  # of the parked task v2-live-loop-warnings

_figure = telemetry._figure
_Series = collections.namedtuple("_Series", "rule outcome calls")


class _Finder:
    """Reads the calls in time order. A series is the calls of one signature since the last change, by their number."""

    def __init__(self):
        self.series, self.found = {}, []
        # Number of the last call that did so: by session, or (session, agent), or (session, file)
        self.changed, self.moved, self.compacted, self.edited = (collections.defaultdict(lambda: -1) for _ in range(4))
        self.edits, self.content = {}, {}
        self.not_judged = collections.Counter()

    def _add(self, n, rule, session, key, since, outcome=None):
        """Add a call to its series, or start another one if something changed after call number `since`."""
        last = self.series.get((rule, session, *key))
        if last is None or since > last.calls[-1] or outcome != last.outcome:
            last = self.series[(rule, session, *key)] = _Series(rule, outcome, [])
            self.found.append(last)
        last.calls.append(n)

    def call(self, n, call):
        session = call.session
        if call.tool in telemetry.SHELLS:
            self._command(n, call)
        elif call.tool == "Read" and call.target_hash and call.output_hash and not call.error:
            since = max(self.moved[session], self.edited[session, call.target_hash], self.compacted[session, call.agent])
            text = (call.target_hash, call.range_start or 1, call.range_limit, call.output_hash)
            self._add(n, "repeated_read", session, (call.agent, *text), since)
        elif call.tool in telemetry.AGENTS:
            # An agent that failed is rightly called again
            self._add(n, "repeated_agent", session, (call.input_hash,), n if call.error else self.changed[session], bool(call.error))
        elif call.tool in telemetry.WRITERS and not call.error:
            self._edit(n, call)
            self.changed[session] = self.edited[session, call.target_hash] = n
        elif call.tool in OTHER_CHECKOUT:
            self.changed[session] = self.moved[session] = n
        elif call.tool.startswith("mcp__"):  # nothing tells whether it writes
            self.changed[session] = n

    def _command(self, n, call):
        session, since, failed = call.session, self.changed[call.session], bool(call.error)
        changes = commands.WRITES if call.changes is None else max(call.changes, call.wrote or 0)
        same = (call.agent, call.folder_hash, call.input_hash)
        if call.family in POLLING:
            self._add(n, "polling", session, same, since)
        else:  # a success ends the series of failures
            self._add(n, "failing_command", session, same, since, failed)
        if call.suite and changes == commands.READS:  # else it may edit files, then test them
            self._add(n, "full_suite", session, (call.suite,), since, failed)
        elif call.suite or call.changes is None:
            self.not_judged["full_suite"] += 1
        self.not_judged["failing_command"] += call.changes is None
        # Recorded after its own series: a script that fails again is not explained by its own writes
        if changes != commands.READS:
            self.changed[session] = n
        if changes == commands.MOVES:
            self.moved[session] = n

    def _edit(self, n, call):
        file, before, after = (call.session, call.target_hash), call.before_hash, call.after_hash
        if call.tool == "Write":  # replaces the whole file, whose former content is known if it was written so too
            before = self.content.get(file)
        self.content[file] = after if call.tool == "Write" else None
        if after is None:
            self.not_judged["restored_edit"] += call.tool in ("Edit", "Write")  # the other tools are not followed
        elif before is not None and before != after:
            pair, moved = (*file, *sorted((before, after))), self.moved[call.session]
            last, written = self.edits.get(pair, (-1, None))
            if last > moved and written == before:  # not the same change made in another place
                self._add(n, "restored_edit", call.session, pair[1:], moved)
            self.edits[pair] = n, after


def _repeats(series):
    """Numbers of the calls that brought nothing new."""
    return series.calls if series.rule == "restored_edit" else series.calls[1:]


def _distinct(found):
    """Number of loops, those whose repeats were all counted by another rule left out."""
    seen, count = set(), 0
    for series in sorted(found, key=lambda s: -len(s.calls)):
        count += not seen.issuperset(_repeats(series))
        seen.update(_repeats(series))
    return count


def detect(requests, calls, moments):
    """Loops among the rows given by `telemetry.load`."""
    finder = _Finder()
    compactions = collections.deque(m for m in moments if m.kind == "compaction")
    for n, call in enumerate(calls):
        while compactions and compactions[0].at <= call.at:
            done = compactions.popleft()
            finder.compacted[done.session, done.agent] = n
        finder.call(n, call)
    size = {r.id: telemetry._context(r) + r.output for r in requests}
    calls_of = collections.Counter(call.request for call in calls)

    def describe(found):
        """The tokens of a request are divided between its calls."""
        repeats = [calls[n] for n in {n for series in found for n in _repeats(series)}]
        paid = [size[call.request] / calls_of[call.request] for call in repeats if call.request in size]
        return {"loops": len(found), "calls": len(repeats), "sessions": len({call.session for call in repeats}),
                "tokens": {"value": round(sum(paid)), "n": len(paid), "kind": "heuristic"}}

    loops = {rule: [s for s in finder.found if s.rule == rule and len(s.calls) >= needed and (rule != "failing_command" or s.outcome)]
             for rule, needed in RULES.items()}
    shells = sum(call.tool in telemetry.SHELLS for call in calls)
    could_judge = {"failing_command": shells, "full_suite": shells, "restored_edit": sum(c.tool in ("Edit", "Write") and not c.error for c in calls)}
    rules = {}
    for rule, needed in RULES.items():
        skipped = finder.not_judged[rule]
        state = "ok" if not skipped else "partial" if could_judge[rule] > skipped else "unavailable"
        rules[rule] = {"state": state, "needed": needed, "not_judged": skipped, **describe(loops[rule])}
    everything = [series for found in loops.values() for series in found]
    total = describe(everything)
    total["loops"] = _figure(_distinct(everything), len(calls), "heuristic")
    total["not_judged"] = _figure(max(finder.not_judged.values(), default=0), len(calls))
    total["share"] = telemetry._share(total["tokens"]["value"], sum(size.values()), len(size), "heuristic")
    largest = []
    for series in everything:
        first, last = calls[series.calls[0]], calls[series.calls[-1]]
        largest.append({"rule": series.rule, "session": first.session, "agent": first.agent, "family": first.family, "calls": len(series.calls),
                        "first": telemetry._iso(first.at), "last": telemetry._iso(last.at), "tokens": describe([series])["tokens"]["value"]})
    largest.sort(key=lambda entry: -entry["tokens"])
    return {"rules": rules, "total": total, "largest": largest[:MAX_LARGEST],
            "polling": describe([s for s in finder.found if s.rule == "polling" and len(s.calls) >= POLLING_CALLS])}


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
