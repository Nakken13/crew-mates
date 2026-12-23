# -*- coding: utf-8 -*-
"""Which open tasks to run together, in which order, with how many sessions (V2-28).

`count` says how many batches *can* run at the same time, this says whether they *should*.
Read-only: it advises, `CLAUDE_BATCH.md` stays in the user's hands. Durations are relative units
taken from the `Complexity:` line (S=1, M=2, L=4), not hours. Task states, zones, blockers and
claims are read by the functions of `crew_hook.py`, with the rules of `count_batches`.
Command: `plan [--sessions 1|2|4]`.
"""
import argparse
import collections
import datetime
import heapq
import itertools
import os
import re
import subprocess
import sys

import crewlib
from crewlib import store

UNITS = {"S": 1, "M": 2, "L": 4}
DEFAULT_UNITS = 2
LOW_MEMORY = 4 * 1024 ** 3
MIN_COCHANGES = 3  # fewer common commits may be chance
MAX_GROUPS = 50
_COMPLEXITY_RE = re.compile(r"\bComplexit(?:y|é)\s*\**\s*:\s*\**\s*([SML])\b")
_RISK_RE = re.compile(r"\b(?:Risk|Risque)\s*\**\s*:\s*\**\s*R([0-4])\b")

OVERLAP, DEPENDENCY = "overlapping zones", "direct dependency"
COCHANGE, FOLDER = "files that change together", "same folder"


class _Task:
    def __init__(self, slug, text, section, hook):
        self.name = slug.removesuffix(".md")
        size, risk = _COMPLEXITY_RE.search(text), _RISK_RE.search(text)
        self.units = UNITS[size[1]] if size else DEFAULT_UNITS
        self.top_risk = bool(risk) and risk[1] == "4"
        self.section = section
        self.unit = hook._batch_key(section["header"]) if section else self.name  # what one session takes
        own = _real_paths(hook._zone_paths(hook._zone_raw(text)))
        self.zone = own or _real_paths(section["zone_paths"] if section else ())
        expanded = _expand(self.zone, hook)
        self.paths = _segments(expanded)
        self.files = {"/".join(p) for p in self.paths}
        self.folders = set(map(_folder, expanded))
        self.waits = {b.removesuffix(".md") for b in hook._blocker_refs(text)} - {self.name}
        self.running, self.tail = False, self.units
        self.overlaps, self.cochanged, self.apart = set(), set(), set()  # names of other tasks


def _real_paths(zone):
    """Without the `<placeholders>` of a template."""
    return {z for z in zone if not (z.startswith("<") and z.endswith(">"))}


def _expand(zone, hook):
    return {p for z in zone for p in hook._expand_brace_glob(z)}


def _segments(paths):
    return {tuple(p.rstrip("/").split("/")) for p in paths}


def _folder(path):
    """Folder a zone path is about: itself for `src/` or an existing folder, else its parent."""
    if path.endswith("/") or (not path.startswith(("/", "\\")) and os.path.isdir(os.path.join(crewlib.project_root(), path))):
        return path.rstrip("/")
    return path.rpartition("/")[0]


# --- reading the tasks ------------------------------------------------------

def _load():
    """({name: open task}, {name: why it is not planned}), same rules as `count_batches`."""
    hook = crewlib._hook()
    locks = hook.load_locks()
    hook.purge_stale_locks(locks, datetime.datetime.now())  # our copy only
    locked = {t for info in locks.get("sessions", {}).values() if isinstance(info, dict)
              for t in info.get("tasks") or [] if isinstance(t, str)}
    names = {d: set(hook._task_names(hook.DIRS[d])) for d in ("TODO", "CURRENT_TASKS", "PAUSED")}
    running = names["CURRENT_TASKS"] | locked
    owners = hook.task_owners(hook.load_sections())
    ignored, remote = set(), {}
    if hook.claims_enabled():  # local view of the claims, never a fetch
        ignored, me = hook.load_ignored(), hook._claims_identity()
        claims = hook._claims_expire(hook._claims_local()[1], hook._claims_now())
        remote = {s: e for s, e in sorted(claims.items()) if hook._claimed_by_other(e, me)}

    tasks, left_out = {}, {}
    rank = {slug: i for i, slug in enumerate(owners)}  # file order = priority
    for slug in sorted(hook._open_tasks(owners, locked), key=lambda s: (rank.get(s, len(rank)), s)):
        folder = next((d for d in ("CURRENT_TASKS", "TODO", "PAUSED") if slug in names[d]), None)
        text = hook._read_task(hook.DIRS[folder] / slug) if folder else ""
        task = _Task(slug, text, owners.get(slug), hook)
        tasks[task.name] = task
        if slug in running:
            task.running = True
        elif folder == "PAUSED":
            left_out[task.name] = "paused"
        elif slug in ignored:
            left_out[task.name] = "another developer's task"
        elif hook._is_draft(text):
            left_out[task.name] = "draft"
        elif task.section and hook._is_placeholder_section(task.section):
            left_out[task.name] = "its batch still has a template placeholder"
        else:
            claim = _claim_on(task, slug, remote, hook)
            if claim:
                left_out[task.name] = f"remote claim: {claim[0]} ({claim[1].get('owner')})"
    for task in tasks.values():
        task.waits &= tasks.keys()  # a closed task blocks nobody
    return tasks, left_out


def _claim_on(task, slug, remote, hook):
    """First claim of another developer on the task, its batch or their zones."""
    section = task.section or {"slugs": {slug}, "zone_paths": ()}
    zone = task.zone | set(section["zone_paths"])
    return next(((s, e) for s, e in remote.items()
                 if s in section["slugs"] or hook._claims_zone_clash(zone, e.get("zone"))), None)


# --- dependencies -----------------------------------------------------------

def _peel(graph):
    """(nodes in an order where each comes after its successors, nodes left: on a cycle or before one)."""
    before, count = collections.defaultdict(list), {n: len(after) for n, after in graph.items()}
    for node, after in graph.items():
        for other in after:
            before[other].append(node)
    order = [n for n, c in count.items() if not c]
    for node in order:  # grows while it is read
        for other in before[node]:
            count[other] -= 1
            if not count[other]:
                order.append(other)
    return order, graph.keys() - set(order)


def _reverse(graph):
    out = {n: set() for n in graph}
    for node, others in graph.items():
        for other in others:
            out[other].add(node)
    return out


def _looping(waits):
    """Tasks on a dependency cycle, or between two."""
    return _peel(waits)[1] & _peel(_reverse(waits))[1]


def _cycles(waits):
    """Cycles of the dependency graph. What cannot be on one is removed first: the engine's
    search is recursive, a long chain would exhaust the stack."""
    left = _looping(waits)
    return [list(c) for c in crewlib._hook()._dependency_cycles({n: sorted(waits[n] & left) for n in left})]


def _critical_path(tasks):
    """Set `tail` (units from the start of a task to the end of its longest chain) and return the
    longest chain. Tasks on a cycle, or between two, have no such length and count for nothing."""
    waits = {n: t.waits for n, t in tasks.items()}
    looping = _looping(waits)
    after = {n: names - looping for n, names in _reverse(waits).items() if n not in looping}
    position, following = {n: i for i, n in enumerate(tasks)}, {}
    for name in _peel(after)[0]:
        following[name] = max(after[name], key=lambda n: (tasks[n].tail, -position[n]), default=None)
        if following[name]:
            tasks[name].tail += tasks[following[name]].tail
    path, name = [], max(following, key=lambda n: (tasks[n].tail, -position[n]), default=None)
    while name:
        path.append(name)
        name = following[name]
    return {"tasks": path, "units": tasks[path[0]].tail if path else 0, "label": "estimated"}


# --- affinity ---------------------------------------------------------------

def _cochanges(files):
    """{(file, file): common commits} from the repository index. {} unless it was already built by
    `index update`: a report must not create it."""
    try:
        from crewlib import index
        if store.info()["schema"].get("index") != len(index.tables().migrations):
            return {}
        return index.cochanges(files)
    except Exception:  # optional: without it the plan is only less informed
        return {}


def _overlapping(paths):
    """{name: names whose paths overlap its own}, `paths` being {name: paths as tuples of segments}.
    Rule of `crew_hook._path_overlaps` (one path is a parent of the other), by lookup: comparing
    each pair of paths takes several seconds on 500 tasks."""
    exact, found = collections.defaultdict(set), {name: set() for name in paths}
    for name, own in paths.items():
        for path in own:
            exact[path].add(name)
    for name, own in paths.items():
        for path in own:
            for depth in range(1, len(path) + 1):
                for other in exact.get(path[:depth], ()):
                    if other != name:
                        found[name].add(other)
                        found[other].add(name)
    return found


def _relate(tasks):
    """Fill `overlaps`, `cochanged` and `apart` (tasks that must not run at the same time)."""
    units, reserved, folders = collections.defaultdict(set), collections.defaultdict(set), collections.defaultdict(set)
    hook = crewlib._hook()
    for name, task in tasks.items():
        if task.section and task.unit not in units:  # once per batch
            reserved[task.unit] |= _segments(_expand(_real_paths(task.section["zone_paths"]), hook))
        units[task.unit].add(name)
        reserved[task.unit] |= task.paths
        for folder in task.folders:
            folders[folder].add(name)
    by_task, by_unit = _overlapping({n: t.paths for n, t in tasks.items()}), _overlapping(reserved)
    for name, task in tasks.items():
        # A running batch reserves its whole zone, whatever the task: two such batches never run together.
        task.overlaps = by_task[name].union(*(units[u] for u in by_unit[task.unit]))
        task.apart |= task.overlaps
        if task.top_risk:
            for other in set().union(*(folders[f] for f in task.folders)) - {name}:
                task.apart.add(other)
                tasks[other].apart.add(name)
    _relate_by_history(tasks)


def _relate_by_history(tasks):
    """`cochanged`: more than half of the files of *each* task usually change with the other's."""
    users = collections.defaultdict(set)
    for name, task in tasks.items():
        for file in task.files:
            users[file].add(name)
    linked = collections.defaultdict(set)  # (task, other task) -> files of the first one
    for (a, b), count in _cochanges(set(users)).items():
        if count >= MIN_COCHANGES:
            for one, two in itertools.product(users.get(a, ()), users.get(b, ())):
                if one != two:
                    linked[one, two].add(a)
                    linked[two, one].add(b)
    for (one, two), files in linked.items():
        if all(2 * len(linked[pair]) > len(tasks[pair[0]].files) for pair in ((one, two), (two, one))):
            tasks[one].cochanged.add(two)


def _affinity(a, b):
    """Reasons to give two tasks to the same session, strongest first."""
    return [reason for reason, holds in ((OVERLAP, b.name in a.overlaps), (COCHANGE, b.name in a.cochanged),
                                         (DEPENDENCY, b.name in a.waits or a.name in b.waits),
                                         (FOLDER, not a.folders.isdisjoint(b.folders))) if holds]


def _grouping(tasks):
    """(first groups, number of groups): batches, or tasks without a batch, that would be better as
    one. Only overlapping zones make it mandatory; a common folder or a dependency alone is no reason."""
    found, position = collections.defaultdict(list), {n: i for i, n in enumerate(tasks)}
    for name, task in tasks.items():
        for other in task.overlaps | task.cochanged:
            if position[name] < position[other] and task.unit != tasks[other].unit:
                found[tuple(sorted((task.unit, tasks[other].unit)))].append((name, other))
    mandatory = {between: any(b in tasks[a].overlaps for a, b in pairs) for between, pairs in found.items()}
    kept = heapq.nsmallest(MAX_GROUPS, found, key=lambda g: (not mandatory[g], -len(found[g]), g))
    groups = []
    for between in kept:
        reasons = {reason for a, b in found[between] for reason in _affinity(tasks[a], tasks[b])}
        groups.append({"between": list(between), "mandatory": mandatory[between],
                       "tasks": sorted({n for pair in found[between] for n in pair}, key=position.get),
                       "reasons": [reason for reason in (OVERLAP, COCHANGE, DEPENDENCY, FOLDER) if reason in reasons]})
    return groups, len(found)


# --- schedule ---------------------------------------------------------------

def _schedule(tasks, sessions):
    """List scheduling: [[(name, start, end)] per session]. Running tasks first, then the longest
    remaining path; a task goes to the free session whose last task is the closest."""
    waiting = sorted(tasks, key=lambda n: (not tasks[n].running, -tasks[n].tail))  # stable: priority order
    lanes, free, busy, done, now = [[] for _ in range(sessions)], set(range(sessions)), [], set(), 0
    while True:
        current = {name for _, _, name in busy}
        for name in list(waiting):
            if not free:
                break
            task = tasks[name]
            if (task.running or task.waits <= done) and current.isdisjoint(task.apart):
                lane = max(free, key=lambda i: (len(_affinity(tasks[lanes[i][-1][0]], task)) if lanes[i] else 0, -i))
                free.remove(lane)
                lanes[lane].append((name, now, now + task.units))
                heapq.heappush(busy, (now + task.units, lane, name))
                current.add(name)
                waiting.remove(name)
        if not busy:
            return lanes
        now = busy[0][0]
        while busy and busy[0][0] == now:
            _, lane, name = heapq.heappop(busy)
            free.add(lane)
            done.add(name)


def _measure(lanes):
    """(length of the plan, share of it that each session works)."""
    length = max((lane[-1][2] for lane in lanes if lane), default=0)
    return length, [sum(end - start for _, start, end in lane) / length if length else 0 for lane in lanes]


def _recommend(tasks, asked):
    """(schedule, length, shares, why): fewer sessions as long as one is idle more than half of the plan."""
    lanes = _schedule(tasks, asked)
    length, shares = _measure(lanes)
    asked_length = length
    while len(lanes) > 1 and min(shares) < 0.5:
        lanes = _schedule(tasks, len(lanes) - 1)
        length, shares = _measure(lanes)
    if not length:
        return [], 0, [], "no task can be planned"
    if len(lanes) == asked:
        return lanes, length, shares, "each session works at least half of the plan" if asked > 1 else "as asked"
    return lanes, length, shares, ("with more, at least one would be idle more than half of the plan; "
                                   f"length {length} units instead of {asked_length} with {asked}")


# --- memory -----------------------------------------------------------------

def _linux_free(text):
    m = re.search(r"^MemAvailable:\s*(\d+) kB", text, re.MULTILINE)
    return int(m[1]) * 1024 if m else None


def _macos_free(text):
    size = re.search(r"page size of (\d+) bytes", text)
    pages = re.findall(r"^Pages (?:free|inactive|speculative):\s*(\d+)", text, re.MULTILINE)
    return int(size[1]) * sum(map(int, pages)) if size and pages else None


def _windows_free():
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (name, ctypes.c_ulonglong) for name in ("total", "available", "total_page", "available_page",
                                                    "total_virtual", "available_virtual", "extended")]
    status = Status(length=ctypes.sizeof(Status))
    return status.available if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None


def free_memory():
    """Bytes a new program can use without swapping, None when unknown."""
    try:
        if sys.platform == "win32":
            return _windows_free()
        if sys.platform == "linux":
            with open("/proc/meminfo", encoding="ascii") as f:
                return _linux_free(f.read())
        if sys.platform == "darwin":
            r = subprocess.run(["vm_stat"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
            return _macos_free(r.stdout)
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        pass
    return None


def _memory():
    free = free_memory()
    if free is None:
        return {"state": "unavailable", "label": "unavailable"}
    return {"state": "low" if free < LOW_MEMORY else "ok", "free_gb": round(free / 1024 ** 3, 1), "label": "measured"}


# --- command ----------------------------------------------------------------

def plan(sessions=2):
    """The whole answer of the command, `report` included."""
    tasks, left_out = _load()
    path = _critical_path(tasks)
    cycles = _cycles({n: t.waits for n, t in tasks.items()})
    no_zone = [n for n, t in tasks.items() if not t.zone and n not in left_out]
    mine = {n: t for n, t in tasks.items() if n not in left_out and t.zone}
    _relate(mine)
    lanes, length, shares, why = _recommend(mine, sessions)
    slots = {name: (start, end) for lane in lanes for name, start, end in lane}
    in_cycle = {n for cycle in cycles for n in cycle}
    for name in mine.keys() - slots.keys():
        left_out[name] = ("on a dependency cycle" if name in in_cycle else
                          "waits for " + ", ".join(sorted(mine[name].waits - slots.keys())))
    grouping, grouping_total = _grouping(mine)
    out = {
        "ok": True, "asked_sessions": sessions, "recommended_sessions": len(lanes), "why": why,
        "length": length, "critical_path": path, "label": "estimated",
        "schedule": [{"session": i, "busy_share": round(share, 2),
                      "tasks": [{"task": n, "start": start, "end": end} for n, start, end in lane]}
                     for i, (lane, share) in enumerate(zip(lanes, shares), 1)],
        "running": [n for n, t in tasks.items() if t.running],
        "grouping": grouping, "grouping_total": grouping_total, "to_split": _to_split(mine, slots),
        "cycles": cycles, "no_zone": no_zone,
        "not_planned": [{"task": n, "reason": left_out[n]} for n in tasks if n in left_out],
        "memory": _memory(),
    }
    out["report"] = _report(out)
    return out


def _to_split(tasks, slots):
    """Batches with two tasks planned at the same time: `/crew-start` allows one session per batch."""
    last_end, found = {}, set()
    for name in sorted(slots, key=slots.get):
        unit, (start, end) = tasks[name].unit, slots[name]
        if start < last_end.get(unit, 0):
            found.add(unit)
        last_end[unit] = max(end, last_end.get(unit, 0))
    return sorted(found)


def _some(items, limit, separator=", "):
    """The first items, then how many are left."""
    items = list(items)
    return separator.join(items[:limit]) + (f"{separator}… +{len(items) - limit}" if len(items) > limit else "")


def _report(r):
    """At most 25 lines, whatever the number of tasks."""
    n, asked = r["recommended_sessions"], r["asked_sessions"]
    path = r["critical_path"]
    lines = [f"**{n} session{'s' if n != 1 else ''} recommended** ({asked} asked): {r['why']}",
             f"Length: {r['length']} units (estimated: S=1, M=2, L=4). Critical path: {path['units']} units"
             + (f", {_some(path['tasks'], 12, ' → ')}" if path["tasks"] else "")]
    if r["schedule"]:
        lines += ["", "| Session | Busy | Tasks (start-end) |", "|---|---|---|"]
        lines += [f"| {s['session']} | {s['busy_share']:.0%} | "
                  + _some((f"{t['task']} ({t['start']}-{t['end']})" for t in s["tasks"]), 12) + " |" for s in r["schedule"]]
        lines.append("")
    if 0 < n < len(r["running"]):
        lines.append(f"Already running: {len(r['running'])} tasks, more than the sessions recommended")
    for g in r["grouping"][:3]:
        lines.append(f"{'Must share a batch' if g['mandatory'] else 'Could share a batch'}: {' + '.join(g['between'])}"
                     f" ({', '.join(g['reasons'])}: {_some(g['tasks'], 4)})")
    if r["grouping_total"] > 3:
        lines.append(f"… and {r['grouping_total'] - 3} other groupings (JSON `grouping`)")
    if r["to_split"]:
        lines.append(f"Runs tasks of one batch in parallel, split it first: {_some(r['to_split'], 5)}")
    if r["cycles"]:
        lines.append("Dependency cycles: " + _some((_some([*c, c[0]], 8, " → ") for c in r["cycles"]), 3, " ; "))
    if r["no_zone"]:
        lines.append(f"No zone, not planned: {_some(r['no_zone'], 8)}")
    if r["not_planned"]:
        lines.append("Not planned: " + _some((f"{t['task']} ({t['reason']})" for t in r["not_planned"]), 5))
    if r["memory"]["state"] == "low":
        lines.append(f"Memory: {r['memory']['free_gb']} GB free (measured), avoid opening a new session now")
    return "\n".join(lines)


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py plan")
    parser.add_argument("--sessions", type=int, choices=(1, 2, 4), default=2, help="sessions available (default 2)")
    return plan(parser.parse_args(argv).sessions)
