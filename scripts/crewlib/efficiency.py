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
MAX_REST_ROWS = 3
WIDTH = 120
CLASSES = telemetry.TOKENS[:4]

_FAILED_RE = re.compile(r"^\s*[-*]\s.*?:\s*(?:FAIL|BLOCKED|NOT RUN)\b", re.MULTILINE)
_REVIEW_RE = re.compile(r"^Review\s*:(.*)$", re.MULTILINE)
_FINDINGS_RE = re.compile(r"(\d+)\s+(Critical|Important|Minor)\b")
_NO_FINDING_RE = re.compile(r"\bno (?:(?:critical|important|minor|serious|or|and),? )*(?:finding|issue)s?\b", re.IGNORECASE)
_REGRESSION_RE = re.compile(r"^[ \t>*-]*Regression of\s*:(.*)$", re.MULTILINE | re.IGNORECASE)

_figure, _context = telemetry._figure, telemetry._context


# --- attribution ------------------------------------------------------------

def _end(span):
    return float("inf") if span["end"] is None else span["end"]


def _covers(span, at):
    """A deduced end is the time of the last request, which belongs to the period."""
    return span["start"] <= at and (at < _end(span) or span["estimated"] and at == span["end"])


class _Periods:
    """The periods of work, by session."""

    def __init__(self, spans):
        self.by_session = collections.defaultdict(list)
        for span in spans:
            self.by_session[span["session"]].append(span)

    def find(self, session, at):
        """(period, shared): the period of `session` at that time or None, and whether something else shares the moment."""
        span = next((s for s in reversed(self.by_session.get(session, ())) if _covers(s, at)), None)
        return span, bool(span) and any(_covers({**o, "estimated": at == span["end"]}, at) for o in span["overlaps"])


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
    first = re.split(r"re-review", line[1], maxsplit=1, flags=re.IGNORECASE)[0]
    found = _FINDINGS_RE.findall(first)
    if found:
        return all(int(n) == 0 or level == "Minor" for n, level in found)
    return True if _NO_FINDING_RE.search(first) else None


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
    for folder in hook.LINT_FOLDERS:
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
    """Medians of the closed tasks not known to have failed (`n`), and the quality of all the closed ones (`closed`)."""
    rows = [(t, m) for t in tasks for m in t["models"] if m["model"] == model]
    good = [m for t, m in rows if t["validated"]["value"] is not False]
    side = {"n": len(good), "closed": len(rows)}
    for name in CLASSES:
        figures = [m["tokens"][name] for m in good]
        kind = "estimated" if any(f["kind"] == "estimated" for f in figures) else "measured"
        side[name] = _figure(statistics.median(f["value"] for f in figures) if good else None, len(good), kind)
    passes = [t["first_pass"]["value"] for t, _ in rows if t["first_pass"]["value"] is not None]
    side["first_pass"] = _figure(sum(passes), len(passes), "heuristic")
    for name in ("reopened", "regressions"):
        side[name] = _figure(sum(t[name]["value"] for t, _ in rows), len(rows))
    return side


def _compare(here, before):
    """Closed tasks of two groups, model by model."""
    here, before = ([t for t in group if t["state"] == "closed"] for group in (here, before))
    models = []
    for model in sorted({m["model"] for t in here for m in t["models"]}):
        sides = {"here": _side(here, model), "before": _side(before, model)}
        if min(side["n"] for side in sides.values()) >= MIN_TASKS:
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


def _reviewer_runs(spans, requests, after):
    """`requests`: of all time, as a closure of the period may have begun before it. The runs are counted
    for one closure: a reopened task starts again from zero."""
    cycles, cycle, closed = {}, collections.Counter(), {}
    for span in spans:
        cycle[span["task"]] += span["opened_by"] == "reopen"
        cycles[id(span)] = key = (span["task"], cycle[span["task"]])
        if span["state"] == "closed":
            closed[key] = max(span["end"], closed.get(key, 0))
    recent = {key for key, end in closed.items() if end >= after}
    periods, runs = _Periods(spans), collections.defaultdict(set)
    for r in requests:
        span, shared = periods.find(r.session, r.at) if _is_reviewer(r) else (None, False)
        if span and not shared and cycles[id(span)] in recent:
            runs[cycles[id(span)]].add(r.agent)
    above = {key: len(agents) for key, agents in runs.items() if len(agents) > MAX_REVIEWS}
    if above:
        (task, _), most = max(above.items(), key=lambda item: item[1])
        deduced = any(span["estimated"] for span in spans if cycles[id(span)] in above)
        return _advice("reviewer_runs", "estimated" if deduced else "measured", f"more than {MAX_REVIEWS} reviewer runs for one closure",
                       f"closures with more than {MAX_REVIEWS} reviewer runs: {len(above)} of {len(recent)}, up to {most} runs ({_cut(task, 30)})",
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
        start, here, sessions = 0, 0, collections.Counter()  # of the reads of the last 24 h, in time order
        for call in group:
            sessions[call.session] += 1
            here += id(call) in inside
            while call.at - group[start].at >= store.DAY_SEC:
                old = group[start]
                start += 1
                here -= id(old) in inside
                sessions[old.session] -= 1
                if not sessions[old.session]:
                    del sessions[old.session]
            if here and len(sessions) > max(1, found.get(target, 1)):
                found[target] = len(sessions)
    if found:
        return _advice("shared_reads", "heuristic", "the same file read by several sessions within 24 h",
                       f"files read by several sessions within 24 h: {len(found)}, up to {max(found.values())} sessions for one file",
                       "Note what was learned (AGENTS.md or crew knowledge) so the next session need not look again.")


def _first_request(requests, inside):
    """`requests`: all those of the main conversations; `inside`: ids of the ones in the scope."""
    first = {}
    for r in requests:
        first.setdefault(r.session, r)
    by_model = collections.defaultdict(list)
    for r in first.values():
        if id(r) in inside:
            by_model[r.model].append(_context(r))
    above = [(len(sizes), model, statistics.median(sizes)) for model, sizes in by_model.items() if statistics.median(sizes) > FIRST_CONTEXT]
    if above:
        n, model, size = max(above)
        return _advice("first_request", "measured", "first request above 50k tokens (median)",
                       f"a session starts with {_short(size)} tokens before any work (median of {n}, {_cut(_model(model), 20)})",
                       "Turn off the plugins and MCP servers you do not use (/plugin, /mcp).")


def _all_advice(spans, scope, history, after):
    """`scope`, `history`: (requests, calls) of the report, which starts at `after`, and of all time. Most useful first."""
    requests, calls = scope
    main = [r for r in requests if r.agent is None]
    everything = [r for r in history[0] if r.agent is None]
    found = (_long_sessions(main), _reviewer_runs(spans, history[0], after), _output_family(calls), _shared_reads(calls, history[1]),
             _first_request(everything, set(map(id, main))))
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


def _comparison_lines(comparison):
    if not comparison["enough_data"]:
        found = f"{comparison['closed_here']} closed here, {comparison['closed_before']} to compare with"
        return [f"Comparison: not enough data ({found}; {MIN_TASKS} needed on each side with the same model)."]
    m = comparison["models"][0]
    here, before = m["here"], m["before"]
    tokens = ", ".join(f"{name.replace('_', ' ')} {_cell(before[name])} → {_cell(here[name])}" for name in CLASSES[1:])
    passes = " → ".join(f"{_cell(side['first_pass'])}/{side['first_pass']['n']}" for side in (before, here))
    rest = ", ".join(f"{name} {_cell(before[name])} → {_cell(here[name])}" for name in ("reopened", "regressions"))
    return [f"Earlier → this period, {_cut(_model(m['model']), 20)}, closed tasks of any size and risk:",
            f"  medians ({before['n']} → {here['n']} not failed): {tokens}",
            f"  all {before['closed']} → {here['closed']}: first review passed {passes}, {rest}"]


def _fit(items, limit):
    """Lines of the items that fit in `limit`, then a line telling that some are missing."""
    shown = []
    for name, item in items:
        rows = _rows(name, item)
        if len(shown) + len(rows) > limit:
            return [*(shown or rows[:limit]), "… more in the JSON output"]
        shown += rows
    return shown


def _report(out, title, partial):
    lines = [title + (f" · {partial} transcripts not readable: partial figures" if partial else ""), "",
             _line([name if out["view"] == "tasks" or name != "Task" else "Session" for name, _ in COLUMNS])]
    lines += _fit([(t["task"], t) for t in out["tasks"]] or [(s["session"], s) for s in out["sessions"]], MAX_ROWS)
    if out["view"] == "tasks":
        rest = out["unattributed"]
        if rest["models"]:
            lines += _fit([("(unattributed)", rest)], MAX_REST_ROWS)
            lines.append(f"  {rest['shared']} requests at a moment shared by several tasks or sessions, {rest['outside']} outside any task")
        lines += _comparison_lines(out["comparison"])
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
    if not spans:
        return None
    own = [s for s in spans if s["session"] == os.environ.get("CLAUDE_CODE_SESSION_ID")]
    return max(own or spans, key=lambda s: s["start"])["task"]


def _session_view(usage, scope, after):
    """Before any task was recorded (projects updated today): (part of the answer, title, requests, calls)."""
    requests, calls, turns = usage
    requests = [r for r in requests if r.at >= after]
    if scope == "task" and requests:
        requests = [r for r in requests if r.session == requests[-1].session]
    works = collections.defaultdict(_Work)
    for r in requests:
        works[r.session].requests.append(r)
    calls = [c for c in calls if c.at >= after and c.session in works]
    for call in calls:
        works[call.session].calls.append(call)
    for at, ms, session in turns:
        if at >= after and session in works:
            works[session].active.append(ms / 1000)
    sessions = [{"session": s, **_usage(w)} for s, w in sorted(works.items(), key=lambda item: -item[1].requests[-1].at)]
    return {"view": "sessions", "tasks": [], "sessions": sessions}, f"{len(sessions)} sessions (no task recorded yet)", requests, calls


def _task_view(root, spans, usage, chosen, after):
    """Same answer from the periods of work, for the task `chosen` or for those of the period."""
    requests, calls, turns = usage
    works, shared, outside = _attribute(spans, requests, calls, turns)
    entries, now = telemetry.history(root) or [], events._now()
    texts, regressions, by_task = {}, _regressions(root, entries), collections.defaultdict(list)
    for task, _, text in entries:
        texts.setdefault(task, text)  # the newest entry of a reopened task
    for span in spans:
        by_task[span["task"]].append(span)
    if chosen:
        here, periods = {chosen}, _Periods(by_task[chosen])
        requests, calls = works[chosen].requests, works[chosen].calls
        shared, outside = [r for r in shared if periods.find(r.session, r.at)[0]], []
    else:
        here = {task for task, own in by_task.items() if any(_end(s) > after for s in own)}
        requests, calls, shared, outside = ([x for x in rows if x.at >= after] for rows in (requests, calls, shared, outside))
    shown, others = [], []
    for task, own in sorted(by_task.items(), key=lambda item: -max(s["start"] for s in item[1])):
        estimated = any(s["estimated"] for s in own)
        (shown if task in here else others).append(
            {"task": task, "state": own[-1]["state"], "estimated": estimated,
             **_usage(works[task], estimated), **_quality(task, own, texts.get(task), regressions, now)})
    rest, deduced = _Work(), any(t["estimated"] for t in shown)  # a deduced bound also moves what is left
    rest.requests = shared + outside
    out = {"view": "tasks", "tasks": shown, "sessions": [],
           "unattributed": {"kind": "estimated" if deduced else "measured", "estimated": deduced,
                            "shared": len(shared), "outside": len(outside), **_usage(rest, deduced)},
           "comparison": _compare(shown, others)}
    return out, f"{len(shown)} tasks, {len({r.session for r in requests})} sessions", requests, calls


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
    spans = log["intervals"]
    chosen = _chosen(spans, name) if scope == "task" else None
    if name and not chosen:
        return {"ok": False, "error": f"no recorded work on task {name!r}"}
    after = events._now() - WEEK_DAYS * store.DAY_SEC if scope == "week" else 0
    usage = requests, calls, [(at, ms, session) for kind, at, ms, session, _ in moments if kind == "turn"]
    view, title, *used = _task_view(root, spans, usage, chosen, after) if spans else _session_view(usage, scope, after)
    period = {"week": f"last {WEEK_DAYS} days", "all": f"since {datetime.date.fromtimestamp(requests[0].at)}",
              "task": f"task {_cut(chosen, 50)}" if chosen else "latest session"}[scope]
    shown = {t["task"] for t in view["tasks"]}
    advice = _all_advice([s for s in spans if s["task"] in shown], used, (requests, calls), after)
    partial = unavailable + len(done["unreadable"])
    out = {"ok": True, "state": "partial" if partial else "ok", "scope": scope, **view,
           "advice": advice[:MAX_ADVICE], "more_advice": max(0, len(advice) - MAX_ADVICE)}
    out["report"] = _report(out, f"Efficiency · {period}, {title}", partial)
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
