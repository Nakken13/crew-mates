# -*- coding: utf-8 -*-
"""Which session worked on which task, and when (docs/v2/V2_TARGET_ARCHITECTURE.md, D4).

`crew_hook.py` calls `record()` once an operation has succeeded; `intervals()` turns the log into
periods to which usage can be attributed. Times are epoch seconds.
Command: `events intervals`.
"""
import argparse
import datetime
import functools
import json
import os
import pathlib
import time

import crewlib
from crewlib import store

OPENING = ("start", "resume", "reopen")
ENDING = {"pause": "paused", "close": "closed"}
SAME_EVENT_SEC = 5
WAIT_SEC = 0.3  # a start or the end of a turn never waits longer for a busy store


LAST_EVENT = "SELECT event, at FROM task_event WHERE session = ? AND task = ? ORDER BY id DESC LIMIT 1"


def tables():
    # No retention: unlike usage figures, events cannot be rebuilt, and they are few.
    return store.Tables("events", [[
        "CREATE TABLE task_event(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, session TEXT NOT NULL,"
        " task TEXT NOT NULL, event TEXT NOT NULL, batch TEXT)",
        "CREATE INDEX task_event_last ON task_event(task, session, id)",
    ]])


def _now():
    return time.time()


def _opening(db, event, task, in_history):
    """`event`, or `reopen` for a task that was closed: by any session according to the log, else
    according to the history (closed before the log existed, or by hand)."""
    last = db.execute("SELECT event FROM task_event WHERE task = ? ORDER BY id DESC LIMIT 1", (task,)).fetchone()
    closed = last[0] == "close" if last else in_history
    return "reopen" if closed or (event == "start" and in_history) else event


def _already_ended(event, last):
    """`last`: rows of LAST_EVENT. A closed task cannot be paused either."""
    return event in ENDING and bool(last) and last[0][0] in (event, "close")


def record(rows, history=(), at=None):
    """Append [(event, task, session, batch)]; False if the store is unavailable. `history`: tasks that have
    a history entry. A repeated event is dropped: the same one within SAME_EVENT_SEC, or the end of a task
    that has already ended."""
    at = _now() if at is None else at

    def work(db):
        for event, name, session, batch in rows:
            task = name.removesuffix(".md")
            if event in OPENING:
                event = _opening(db, event, task, name in history)
            last = db.execute(LAST_EVENT, (session, task)).fetchall()
            if _already_ended(event, last) or last and last[0][0] == event and abs(at - last[0][1]) < SAME_EVENT_SEC:
                continue
            db.execute("INSERT INTO task_event(at, session, task, event, batch) VALUES (?, ?, ?, ?, ?)",
                       (at, session, task, event, batch))

    with store.open(tables, timeout=WAIT_SEC) as st:
        # The Stop hook repeats the end of a task at every turn while its lock lives: no write lock for that.
        if all(_already_ended(event, st.read(LAST_EVENT, (session, name.removesuffix(".md"))))
               for event, name, session, _ in rows):
            return True
        return st.write(work)


def _last_request(session):
    """Time of the last request in the session's transcript, None if unknown. Only the time is read."""
    hook = crewlib._hook()
    base = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or pathlib.Path.home() / ".claude") / "projects"
    found = []
    for folder in base.iterdir() if base.is_dir() else ():
        path = folder / f"{session}.jsonl"
        if not path.is_file():
            continue
        for line in hook._iter_lines_reverse(path):
            try:
                entry = json.loads(line)
                if entry["type"] == "assistant":
                    stamp = entry["timestamp"].replace("Z", "+00:00")
                    found.append(datetime.datetime.fromisoformat(stamp).timestamp())
                    break
            except (ValueError, KeyError, TypeError, AttributeError):
                continue  # line being written, or another kind of line
    return max(found, default=None)


def _held():
    """{(task, session)} locked by the sessions still alive."""
    hook = crewlib._hook()
    now = datetime.datetime.now()
    return {(task.removesuffix(".md"), session) for session, info in hook.load_locks()["sessions"].items()
            if not hook._session_expired(info, now) for task in info.get("tasks") or []}


def _build(rows):
    """Intervals in opening order. Events are read in recording order, whatever the clock says."""
    spans, running, last_event, ended = [], {}, {}, {}
    last_request = functools.lru_cache(None)(_last_request)

    def end(span, at, state, estimated=False):
        span.update(end=max(at, span["start"]), state=state,
                    estimated=span["estimated"] or estimated or at < span["start"])
        ended[span["task"], span["session"]] = span["end"]

    def lost(span, state="lost", limit=None):
        """End never recorded: the last sign of life of the session, not after `limit`."""
        at = last_request(span["session"]) or last_event[span["session"]]
        end(span, at if limit is None else min(at, limit), state, estimated=True)

    for at, session, task, event, batch in rows:
        last_event[session] = at
        key = (task, session)
        if event in OPENING:
            if key not in running:
                start = max(at, ended.get(key, at))  # the clock went backwards: never count a period twice
                running[key] = {"task": task, "session": session, "batch": batch, "opened_by": event, "start": start,
                                "end": None, "state": "open", "estimated": start != at}
                spans.append(running[key])
            continue
        if key in running:
            end(running.pop(key), at, ENDING[event])
        if event == "close":  # closed for everybody
            for other in [k for k in running if k[0] == task]:
                lost(running.pop(other), "closed", limit=at)
            latest = next((s for s in reversed(spans) if s["task"] == task), None)
            if latest:
                latest["state"] = "closed"
    held = _held() if running else ()
    for key, span in running.items():
        if key not in held:
            lost(span)
    return spans


def intervals():
    """{ok, intervals, gaps}. An interval has `task`, `session`, `batch`, `opened_by` (start, resume, reopen),
    `start`, `end` (None while `state` is open), `state` (open, paused, closed, lost: session killed),
    `estimated` (a bound is deduced, not recorded) and `overlaps`: the periods shared with another task of the
    session or another session on the task. `gaps`: time of a session between two of its intervals."""
    with store.open(tables) as st:
        rows = st.read("SELECT at, session, task, event, batch FROM task_event ORDER BY id")
        if rows is None:
            return {"ok": False, "error": st.reason}
    spans, now = _build(rows), _now()

    def until(span):
        return max(now, span["start"]) if span["end"] is None else span["end"]

    for span in spans:
        span["overlaps"] = [
            {"task": o["task"], "session": o["session"], "start": max(span["start"], o["start"]),
             "end": min(until(span), until(o))}
            for o in spans
            if (o["session"] == span["session"]) != (o["task"] == span["task"])
            and max(span["start"], o["start"]) < min(until(span), until(o))]
    gaps, reached = [], {}
    for span in sorted(spans, key=lambda s: s["start"]):
        session = span["session"]
        if span["start"] > reached.get(session, span["start"]):
            gaps.append({"session": session, "start": reached[session], "end": span["start"]})
        reached[session] = max(until(span), reached.get(session, until(span)))
    return {"ok": True, "intervals": spans, "gaps": gaps}


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py events")
    parser.add_subparsers(dest="action", required=True).add_parser(
        "intervals", help="periods of work per task and session, with overlaps and gaps")
    parser.parse_args(argv)
    return intervals()
