# -*- coding: utf-8 -*-
"""Short report on what the tasks used, their quality, and at most three things worth doing
(docs/v2/BASELINE_AND_BENCHMARK_PLAN.md, § 1 and § 4).

Usage comes from `telemetry`, the periods of work from `events`. A request belongs to a task when it
was made during one of its periods; when several tasks or sessions share that moment, it is left
unattributed rather than divided. A task is always shown whole, even if it started before the period.
Every figure is `{value, n, kind}`, `kind` being measured, estimated (a bound is deduced),
heuristic (a rule that can be wrong) or unavailable. Models are never averaged together.
Command: `efficiency [week|all|task [NAME]]`; `report` in the answer is the text to show.
"""
import argparse
import collections
import datetime
import os
import re
import statistics

import crewlib
from crewlib import events, store, telemetry

MIN_TASKS = 8
WEEK_DAYS = 7
SETTLED_SEC = 14 * store.DAY_SEC  # a closed task is validated once this has passed without a reopening
MAX_REVIEWS = 2
MAX_FAMILY_SHARE = 0.2
MIN_OUTPUT_CHARS = 100_000  # below, one command is easily a large share of nothing
FIRST_CONTEXT = 50_000
MAX_ADVICE = 3
MAX_ROWS = 9
WIDTH = 120
CLASSES = ("input", "output", "cache_read", "cache_write")

_FAILED_RE = re.compile(r"^\s*[-*]\s.*?:\s*(?:FAIL|BLOCKED|NOT RUN)\b", re.MULTILINE)
_REVIEW_RE = re.compile(r"^Review\s*:(.*)$", re.MULTILINE)
_FINDINGS_RE = re.compile(r"(\d+)\s+(Critical|Important|Minor)\b")
_REGRESSION_RE = re.compile(r"^[ \t>*-]*Regression of\s*:(.*)$", re.MULTILINE | re.IGNORECASE)

_figure = telemetry._figure


def _now():
    return events._now()


def _context(request):
    return request.input + request.cache_read + request.cache_write


# --- attribution ------------------------------------------------------------

def _end(span):
    return float("inf") if span["end"] is None else span["end"]


class _Periods:
    """The periods of work, by session."""

    def __init__(self, spans):
        self.by_session = collections.defaultdict(list)
        for span in spans:
            self.by_session[span["session"]].append(span)

    def find(self, session, at):
        """(period, shared): the period of `session` at that time or None, and whether something else shares the moment."""
        span = next((s for s in reversed(self.by_session.get(session, ())) if s["start"] <= at < _end(s)), None)
        return span, bool(span) and any(o["start"] <= at < o["end"] for o in span["overlaps"])


def _alone(span, start, end):
    """Seconds of start..end inside the period and outside what it shares."""
    start, end = max(start, span["start"]), min(end, _end(span))
    total = max(0, end - start)
    for o in sorted(span["overlaps"], key=lambda o: o["start"]):
        shared_from, shared_to = max(start, o["start"]), min(end, o["end"])
        if shared_to > shared_from:
            total -= shared_to - shared_from
            start = shared_to  # two overlaps may cover each other
    return total


class _Work:
    """What was attributed to one task or one session."""

    def __init__(self):
        self.requests, self.calls, self.active, self.cut = [], [], [], False


def _attribute(spans, requests, calls, turns):
    """({task: work}, requests shared, requests outside any task)."""
    periods, tasks, shared, outside = _Periods(spans), collections.defaultdict(_Work), [], []
    for r in requests:
        span, is_shared = periods.find(r.session, r.at)
        (outside if span is None else shared if is_shared else tasks[span["task"]].requests).append(r)
    for call in calls:
        span, is_shared = periods.find(call.session, call.at)
        if span and not is_shared:
            tasks[span["task"]].calls.append(call)
    for at, ms, session in turns:  # recorded when the turn ends, often after the task was closed
        for span in periods.by_session.get(session, ()):
            seconds = _alone(span, at - ms / 1000, at)
            if seconds > 0:
                work = tasks[span["task"]]
                work.active.append(seconds)
                work.cut |= seconds < ms / 1000 - 0.001
    return tasks, shared, outside


# --- figures ----------------------------------------------------------------

def _is_reviewer(request):
    return request.agent is not None and telemetry._agent_label(request.agent_type) == "reviewer"


def _usage(work, estimated=False):
    """Figures of a task or a session, tokens and context by model."""
    kind = "estimated" if estimated else "measured"
    by_model = collections.defaultdict(list)
    for r in work.requests:
        by_model[r.model].append(r)
    models = []
    for model, found in sorted(by_model.items(), key=lambda item: -len(item[1])):
        contexts = [_context(r) for r in found if r.agent is None]
        sums = telemetry._token_sums(found)
        models.append({"model": model, "requests": _figure(len(found), len(found), kind),
                       "context": _figure(round(statistics.fmean(contexts)) if contexts else None, len(contexts), kind),
                       "tokens": {name: _figure(sums[name], len(found), kind) for name in CLASSES}})
    sizes = [call.output_chars for call in work.calls if call.output_chars is not None]
    n = len(work.requests)
    return {
        "models": models,
        "subagent_runs": _figure(len({r.agent for r in work.requests if r.agent is not None}), n, kind),
        "reviewer_runs": _figure(len({r.agent for r in work.requests if _is_reviewer(r)}), n, kind),
        "tool_output": _figure(sum(sizes), len(sizes), kind),
        "active_ms": _figure(round(sum(work.active) * 1000), len(work.active), "estimated" if work.cut else kind),
    }


def _first_pass(entry):
    """Whether the first review found nothing Critical or Important; None when the entry does not tell."""
    line = _REVIEW_RE.search(entry)
    if not line:
        return None
    found = _FINDINGS_RE.findall(re.split(r"re-review", line[1], maxsplit=1, flags=re.IGNORECASE)[0])
    return all(int(n) == 0 or level == "Minor" for n, level in found) if found else None


def _validated(spans, entry, now):
    """(True, False or None, reason)."""
    if spans[-1]["state"] != "closed":
        return None, "not closed"
    closed = None
    for span in spans:
        if span["opened_by"] == "reopen" and closed is not None and span["start"] - closed < SETTLED_SEC:
            return False, "reopened"
        closed = span["end"] if span["state"] == "closed" else closed
    if entry is None:
        return None, "no history entry"
    if _FAILED_RE.search(entry):
        return False, "evidence"
    return (None, "early") if now - closed < SETTLED_SEC else (True, None)


def _regressions(root, entries):
    """Number of tasks that declare a regression of each task."""
    hook = crewlib._hook()
    texts = [text for _, _, text in entries]
    for folder in ("PROBLEMS", "TODO", "CURRENT_TASKS", "PAUSED"):
        texts += [hook._read_task(path) for path in sorted((root / "crew" / folder).glob("*.md"))]
    return collections.Counter(name.removesuffix(".md") for text in texts
                               for name in {n for line in _REGRESSION_RE.findall(text) for n in re.findall(r"[\w.-]+", line)})


def _quality(name, spans, entry, regressions, now):
    first = None if entry is None else _first_pass(entry)
    validated, reason = _validated(spans, entry, now)
    return {"validated": {**_figure(validated, 1, "heuristic"), "reason": reason},
            "first_pass": _figure(first, 1, "heuristic"),
            "reopened": _figure(sum(s["opened_by"] == "reopen" for s in spans), 1),
            "regressions": _figure(regressions[name], 1)}


# --- comparison -------------------------------------------------------------

def _side(tasks, model):
    """Medians of the tasks that used the model, and the quality of these tasks."""
    rows = [(t, m) for t in tasks for m in t["models"] if m["model"] == model]
    side = {"n": len(rows)}
    for name in CLASSES:
        figures = [m["tokens"][name] for _, m in rows]
        kind = "estimated" if any(f["kind"] == "estimated" for f in figures) else "measured"
        side[name] = _figure(statistics.median(f["value"] for f in figures) if rows else None, len(rows), kind)
    passes = [t["first_pass"]["value"] for t, _ in rows if t["first_pass"]["value"] is not None]
    side["first_pass"] = _figure(sum(passes), len(passes), "heuristic")
    for name in ("reopened", "regressions"):
        side[name] = _figure(sum(t[name]["value"] for t, _ in rows), len(rows))
    return side


def _compare(here, before, needed):
    """Closed tasks of two groups, model by model; `before` is None when there is nothing to compare with.
    `needed`: tasks required in the first group."""
    here, before = ([t for t in group or () if t["state"] == "closed" and t["validated"]["value"] is not False] for group in (here, before))
    models = []
    for model in sorted({m["model"] for t in here for m in t["models"]}):
        sides = {"here": _side(here, model), "before": _side(before, model)}
        if sides["here"]["n"] >= needed and sides["before"]["n"] >= MIN_TASKS:
            models.append({"model": model, **sides})
    models.sort(key=lambda m: -m["here"]["n"])
    return {"enough_data": bool(models), "needed": MIN_TASKS, "closed_here": len(here), "closed_before": len(before), "models": models}


# --- advice -----------------------------------------------------------------

def _advice(rule, kind, threshold, evidence, action):
    return {"rule": rule, "kind": kind, "threshold": threshold, "evidence": evidence, "action": action}


def _long_sessions(main):
    long = [r for r in main if _context(r) > telemetry.LONG_CONTEXT]
    if long:
        share = sum(map(_context, long)) / sum(map(_context, main))
        return _advice("long_sessions", "measured", "context above 150k tokens",
                       f"sessions above 150k tokens: {len({r.session for r in long})} of {len({r.session for r in main})}"
                       f" ({share:.0%} of all input, {len(long)} requests)",
                       "Use /clear or a new session between two tasks.")


def _reviewer_runs(spans, requests):
    """The runs are counted for one closure: a reopened task starts again from zero."""
    cycles, cycle, closed = {}, collections.Counter(), set()
    for span in spans:
        cycle[span["task"]] += span["opened_by"] == "reopen"
        cycles[id(span)] = key = (span["task"], cycle[span["task"]])
        if span["state"] == "closed":
            closed.add(key)
    periods, runs = _Periods(spans), collections.defaultdict(set)
    for r in requests:
        span, shared = periods.find(r.session, r.at) if _is_reviewer(r) else (None, False)
        if span and not shared and cycles[id(span)] in closed:
            runs[cycles[id(span)]].add(r.agent)
    above = {key: len(agents) for key, agents in runs.items() if len(agents) > MAX_REVIEWS}
    if above:
        (task, _), most = max(above.items(), key=lambda item: item[1])
        return _advice("reviewer_runs", "measured", f"more than {MAX_REVIEWS} reviewer runs for one closure",
                       f"closures with more than {MAX_REVIEWS} reviewer runs: {len(above)} of {len(closed)}, up to {most} runs ({_cut(task, 30)})",
                       "Fix all findings, then ask for one re-review of the corrections only.")


def _output_family(calls):
    sizes = collections.Counter()
    for call in calls:
        # A command that was not recognized is not one family
        sizes[call.tool if call.tool not in telemetry.SHELLS else call.family or "other"] += call.output_chars or 0
    total = sum(sizes.values())
    del sizes["other"]
    name, size = max(sizes.items(), key=lambda item: item[1], default=(None, 0))
    if total >= MIN_OUTPUT_CHARS and size > MAX_FAMILY_SHARE * total:
        group = "read" if name == "Read" else telemetry._group(name)
        action = {"read": "Search first, then read only the lines needed.",
                  "check": "Run the targeted tests in quiet mode, and the full suite once at the end.",
                  "git": "Start with --stat, then open only the files needed."}.get(group, "Limit its output (filter, head, fewer fields).")
        return _advice("output_family", "heuristic" if name not in telemetry._KNOWN_TOOLS else "measured",
                       f"above {MAX_FAMILY_SHARE:.0%} of the tool output",
                       f"{_cut(name, 40)} gives {size / total:.0%} of the tool output ({_short(size)} of {_short(total)} characters)", action)


def _shared_reads(scope, calls):
    """Files read by several sessions within a day, one of these reads being in the scope. A file has another
    path, hence another identity, in each worktree: the count is a floor."""
    inside, reads, found = set(map(id, scope)), collections.defaultdict(list), {}
    for call in calls:
        if call.tool == "Read" and call.target_hash and not call.error:
            reads[call.target_hash].append(call)
    for target, group in reads.items():
        for n, first in enumerate(group):
            window = [c for c in group[n:] if c.at - first.at < store.DAY_SEC]
            sessions = len({c.session for c in window})
            if sessions > max(1, found.get(target, 1)) and any(id(c) in inside for c in window):
                found[target] = sessions
    if found:
        return _advice("shared_reads", "heuristic", "the same file read by several sessions within 24 h",
                       f"files read by several sessions within 24 h: {len(found)}, up to {max(found.values())} sessions for one file",
                       "Note what was learned (AGENTS.md or crew knowledge) so the next session need not look again.")


def _first_request(requests, sessions):
    """`requests`: all those of the main conversations; `sessions`: those that started in the scope."""
    first = {}
    for r in requests:
        first.setdefault(r.session, r)
    by_model = collections.defaultdict(list)
    for session, r in first.items():
        if session in sessions:
            by_model[r.model].append(_context(r))
    above = [(len(sizes), model, statistics.median(sizes)) for model, sizes in by_model.items() if statistics.median(sizes) > FIRST_CONTEXT]
    if above:
        n, model, size = max(above)
        return _advice("first_request", "measured", "first request above 50k tokens (median)",
                       f"a session starts with {_short(size)} tokens before any work (median of {n}, {_cut(_model(model), 20)})",
                       "Turn off the plugins and MCP servers you do not use (/plugin, /mcp).")


def _all_advice(spans, scope, history):
    """`scope`, `history`: (requests, calls) of the report and of all time. Most useful first."""
    requests, calls = scope
    main = [r for r in requests if r.agent is None]
    everything = [r for r in history[0] if r.agent is None]
    started, inside = {}, set(map(id, main))
    for r in everything:
        started.setdefault(r.session, id(r) in inside)
    found = (_long_sessions(main), _reviewer_runs(spans, requests), _output_family(calls), _shared_reads(calls, history[1]),
             _first_request(everything, {s for s, here in started.items() if here}))
    return [a for a in found if a]


# --- text -------------------------------------------------------------------

def _cut(text, width):
    return text if len(text) <= width else text[:width - 1] + "…"


def _short(value):
    if value < 1000:
        return f"{value:g}"
    for limit, unit in ((999_500, "k"), (float("inf"), "M")):
        if value < limit:
            value /= 1000 if unit == "k" else 1_000_000
            return f"{value:.1f}{unit}" if value < 9.95 else f"{value:.0f}{unit}"


def _model(name):
    return re.sub(r"-\d{8}$", "", name.removeprefix("claude-"))


def _cell(figure, show=_short):
    mark = {"heuristic": "~", "estimated": "≈"}.get(figure["kind"], "")
    return "-" if figure["value"] is None else mark + show(figure["value"])


def _minutes(ms):
    minutes = round(ms / 60_000)
    return f"{minutes // 60}h{minutes % 60:02}" if minutes >= 60 else f"{minutes}m"


def _yes(value):
    return "yes" if value else "no"


COLUMNS = (("Task", -21), ("Model", -10), ("Req", 5), ("Ctx", 5), ("Input", 5), ("Output", 6), ("CacheR", 6), ("CacheW", 6), ("Active", 6),
           ("Agt", 3), ("Rev", 3), ("Tools", 5), ("Valid", 5), ("1st", 4), ("Reop", 4), ("Regr", 4))


def _line(cells):
    return " ".join(_cut(cell, abs(width)).ljust(-width) if width < 0 else cell.rjust(width)
                    for cell, (_, width) in zip(cells, COLUMNS)).rstrip()


def _rows(name, item):
    """Lines of a task or a session: one by model, the figures of the whole on the first one."""
    estimated = item.get("estimated")

    def plain(figure, show=_short):  # the mark is on the name
        return _cell({**figure, "kind": "measured"} if estimated and figure["kind"] == "estimated" else figure, show)

    valid = item.get("validated")
    early = valid and valid.get("reason") == "early"
    quality = [("early" if early else _cell(valid, _yes)), _cell(item["first_pass"], _yes),
               _cell(item["reopened"]), _cell(item["regressions"])] if valid else ["-"] * 4
    whole = [plain(item["active_ms"], _minutes), *(plain(item[key]) for key in ("subagent_runs", "reviewer_runs", "tool_output")), *quality]
    label = _cut(name, 19) + " ≈" if estimated else name
    lines = []
    for n, m in enumerate(item["models"] or [None]):
        cells = ["-"] * 6 if m is None else [plain(m["requests"]), plain(m["context"]), *(plain(m["tokens"][c]) for c in CLASSES)]
        lines.append(_line([label if n == 0 else "", _model(m["model"]) if m else "-", *cells, *(whole if n == 0 else [""] * 8)]))
    return lines


def _comparison_lines(comparison, scope):
    if not comparison["enough_data"]:
        found = f"{comparison['closed_here']} closed here, {comparison['closed_before']} to compare with"
        return [f"Comparison: not enough data ({found}; {MIN_TASKS} needed with the same model)."]
    m = comparison["models"][0]
    here, before = m["here"], m["before"]
    tokens = ", ".join(f"{name.replace('_', ' ')} {_cell(before[name])} → {_cell(here[name])}" for name in CLASSES[1:])

    def quality(side):
        return f"{_cell(side['first_pass'])}/{side['first_pass']['n']}, {_cell(side['reopened'])}, {_cell(side['regressions'])}"

    return [f"{'Other tasks → this one' if scope == 'task' else 'Earlier tasks → this period'}, {_cut(_model(m['model']), 20)},"
            f" {before['n']} and {here['n']} closed tasks of any size and risk; medians of tokens:",
            f"  {tokens}", f"  first pass without a serious finding, reopened, regressions: {quality(before)} → {quality(here)}"]


def _report(out, title, partial):
    lines = [title + (f" · {partial} transcripts not readable: partial figures" if partial else ""), "",
             _line([name if out["view"] == "tasks" or name != "Task" else "Session" for name, _ in COLUMNS])]
    items = [(t["task"], t) for t in out["tasks"]] or [(s["session"], s) for s in out["sessions"]]
    shown = []
    for n, (name, item) in enumerate(items):
        rows = _rows(name, item)
        if shown and len(shown) + len(rows) > MAX_ROWS:
            lines += [*shown, f"… {len(items) - n} more (in the JSON output)"]
            break
        shown += rows[:MAX_ROWS]
    else:
        lines += shown
    if out["view"] == "tasks":
        rest = out["unattributed"]
        if rest["models"]:
            lines.append(_line(["(unattributed)", "all" if len(rest["models"]) > 1 else _model(rest["models"][0]["model"]),
                                _short(rest["shared"] + rest["outside"]), "-", *(_cell(rest["tokens"][c]) for c in CLASSES)]))
            lines.append(f"  {rest['shared']} requests at a moment shared by several tasks or sessions, {rest['outside']} outside any task")
        lines += _comparison_lines(out["comparison"], out["scope"])
    lines.append("")
    more = f" (+{out['more_advice']} in the JSON output)" if out["more_advice"] else ""
    lines.append(f"Worth doing{more}:" if out["advice"] else "Worth doing: nothing above the thresholds.")
    for n, a in enumerate(out["advice"], 1):
        lines += [f"{n}. {a['evidence']} [{a['kind']}]", f"   → {a['action']}"]
    lines += ["~ heuristic · ≈ estimated (after a name: all its usage) · - unavailable · the rest is measured",
              "Ctx: average context · Agt, Rev: subagent and reviewer runs · Tools: characters of output · 1st: first review passed"]
    return "\n".join(_cut(line, WIDTH) for line in lines)


def _nothing(state, reason):
    """An optional report that cannot be made is not an error."""
    return {"ok": True, "state": state, "report": _cut(" ".join(f"Efficiency report: {reason}".split()), WIDTH)}


# --- command ----------------------------------------------------------------

def _chosen(spans, name):
    """Task asked for, else the latest one of this session, else the latest one."""
    if name:
        name = name.removesuffix(".md")
        return name if any(s["task"] == name for s in spans) else None
    own = [s for s in spans if s["session"] == os.environ.get("CLAUDE_CODE_SESSION_ID")]
    return max(own or spans, key=lambda s: s["start"])["task"]


def report(root, scope, name=None):
    done = telemetry.import_new(root)
    if not done["ok"]:
        return _nothing("unavailable", done["error"])
    log = events.intervals()
    if not log["ok"]:
        return _nothing("unavailable", log["error"])
    try:
        requests, calls, moments, _, unavailable = telemetry.load(root)
    except OSError as exc:
        return _nothing("unavailable", str(exc))
    if not requests:
        return _nothing("empty", "no usage found in the transcripts of this project.")
    now, spans = _now(), log["intervals"]
    after = now - WEEK_DAYS * store.DAY_SEC if scope == "week" else 0
    turns = [(at, ms, session) for kind, at, ms, session in moments if kind == "turn"]
    periods = {"week": f"last {WEEK_DAYS} days", "all": f"since {datetime.date.fromtimestamp(requests[0].at)}"}
    partial = unavailable + len(done["unreadable"])

    if not spans:  # projects updated today: no task was recorded yet
        if name:
            return {"ok": False, "error": f"no recorded work on task {name!r}"}
        used = [r for r in requests if r.at >= after]
        if scope == "task" and used:
            used = [r for r in used if r.session == used[-1].session]
        works = collections.defaultdict(_Work)
        for r in used:
            works[r.session].requests.append(r)
        used_calls = [c for c in calls if c.at >= after and c.session in works]
        for call in used_calls:
            works[call.session].calls.append(call)
        for at, ms, session in turns:
            if at >= after and session in works:
                works[session].active.append(ms / 1000)
        sessions = [{"session": s, **_usage(w)} for s, w in sorted(works.items(), key=lambda item: -item[1].requests[-1].at)]
        out = {"view": "sessions", "tasks": [], "sessions": sessions}
        title = f"{periods.get(scope, 'latest session')}, {len(sessions)} sessions (no task recorded yet)"
    else:
        chosen = _chosen(spans, name) if scope == "task" else None
        if scope == "task" and chosen is None:
            return {"ok": False, "error": f"no recorded work on task {name!r}"}
        works, shared, outside = _attribute(spans, requests, calls, turns)
        entries = telemetry.history(root) or []
        texts, regressions, by_task = {}, _regressions(root, entries), collections.defaultdict(list)
        for title, _, text in entries:
            texts.setdefault(title.strip("`"), text)  # the newest entry of a reopened task
        for span in spans:
            by_task[span["task"]].append(span)
        tasks = {}
        for task, own in sorted(by_task.items(), key=lambda item: -max(s["start"] for s in item[1])):
            estimated = any(s["estimated"] for s in own)
            tasks[task] = {"task": task, "state": own[-1]["state"], "estimated": estimated,
                           **_usage(works.get(task) or _Work(), estimated), **_quality(task, own, texts.get(task), regressions, now)}
        if scope == "task":
            own = _Periods(by_task[chosen])
            here = {chosen}
            used, used_calls = works[chosen].requests, works[chosen].calls
            shared, outside = [r for r in shared if own.find(r.session, r.at)[0]], []
        else:
            here = {task for task, own in by_task.items() if any(_end(s) > after for s in own)}
            used, used_calls, shared, outside = ([x for x in rows if x.at >= after] for rows in (requests, calls, shared, outside))
        rest = _Work()
        rest.requests = shared + outside
        sums = telemetry._token_sums(rest.requests)
        shown = [t for task, t in tasks.items() if task in here]
        others = [t for task, t in tasks.items() if task not in here]
        out = {"view": "tasks", "tasks": shown, "sessions": [],
               "unattributed": {"kind": "measured", "shared": len(shared), "outside": len(outside), "models": _usage(rest)["models"],
                                "tokens": {c: _figure(sums[c], len(rest.requests)) for c in CLASSES}},
               "comparison": _compare(shown, others, 1 if scope == "task" else MIN_TASKS)}
        title = f"task {_cut(chosen, 50)}" if chosen else f"{periods[scope]}, {len(shown)} tasks, {len({r.session for r in used})} sessions"

    advice = _all_advice([s for s in spans if any(t["task"] == s["task"] for t in out["tasks"])], (used, used_calls), (requests, calls))
    out = {"ok": True, "state": "partial" if partial else "ok", "scope": scope, **out,
           "advice": advice[:MAX_ADVICE], "more_advice": max(0, len(advice) - MAX_ADVICE)}
    out["report"] = _report(out, f"Efficiency · {title}", partial)
    return out


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py efficiency")
    parser.add_argument("scope", nargs="?", choices=("task", "week", "all"), default="week")
    parser.add_argument("name", nargs="?", help="with `task`: which one (default: the latest of this session)")
    args = parser.parse_args(argv)
    if args.name and args.scope != "task":
        parser.error("a name is only accepted after `task`")
    if not telemetry._enabled():
        return _nothing("off", "usage collection is off (`telemetry` in CREW_CONFIG.md).")
    return report(crewlib.main_root(), args.scope, args.name)
