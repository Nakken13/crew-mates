# -*- coding: utf-8 -*-
"""Which model and effort for a phase of a task (docs/v2/V2_TARGET_ARCHITECTURE.md, D7).

One table applied by a script, instead of rules to remember. It is advice: nothing here changes the model of
the session or starts an agent, and no model is asked. Only aliases, never a dated id.

    route.advise("review", "R3", "my-task")
    python crew_tools.py route advise review --risk R3 --task my-task [--failure "<what failed>" ...]
    python crew_tools.py route report [my-task]     # what was advised, and what was used

The lines `Model:` and `Effort:` of the task win; they cannot weaken a judgment (review, consult).
"""
import argparse
import collections
import re

import crewlib
from crewlib import config, contracts, store

SESSION = "inherit"  # the model of the session
MODELS = {"haiku": 0, "sonnet": 1, SESSION: 2, "opus": 2, "fable": 2}  # rank
EFFORTS = ("low", "medium", "high", "xhigh", "max")
ASK = "ask the user"
JUDGMENTS = ("review", "re-review", "consult")

_REVIEW = (("R0", "session", SESSION, "medium", "small and isolated, your own read of the diff is enough"),
           ("R2", "subagent", "sonnet", "medium", "a smaller model misses subtle bugs"),
           ("R3", "subagent", SESSION, "high", "a missed bug costs too much here"))
# {phase: ((from this risk level, strategy, model, effort, why), ...)}. Never `haiku` from R3.
TABLE = {
    "explore": (("R0", "subagent", "haiku", "low", "locating, no judgment"),
                ("R3", "subagent", "sonnet", "medium", "a file missed costs too much here")),
    "classify": (("R0", "subagent", "sonnet", "medium", "an incomplete zone defeats the anti-collision"),),
    "implement": (("R0", "session", SESSION, "low", "text or mechanical change"),
                  ("R1", "session", SESSION, "medium", "normal change"),
                  ("R3", "session", SESSION, "high", "a mistake costs too much here")),
    "review": _REVIEW,
    "re-review": _REVIEW,
    "consult": (("R0", "subagent", SESSION, "high", "arbitration needs the strongest judgment"),),
}
PHASES = tuple(TABLE)

_LINE_RE = re.compile(r"(?:^|·)[ \t]*(?:[-*][ \t]+)?(Model|Modèle|Effort)[ \t]*:[ \t]*([^·\n]*)", re.MULTILINE)
# What changes from one run to the next in the same failure: address, line number (`a.py:12:3`), duration.
_VARYING_RE = re.compile(r"\b0x[0-9a-f]+\b|\bline \d+|(\.[a-z]\w{0,4}):\d+(?::\d+)?\b"
                         r"|\b\d+(?:\.\d+)? ?(?:m?s|sec|seconds?)\b")


# --- the task ----------------------------------------------------------------------------------------

def _estimate(name, text):
    """(level, why) before any change exists: from the zone, or the `Risk:` line when it is higher."""
    from crewlib import risk  # here: a broken risk.py may not disable the rest
    hook = crewlib._hook()
    paths = [p for zone in hook._task_zone(name, text) for p in hook._expand_brace_glob(zone)]
    found = risk.assess(dict.fromkeys(paths, 0), None, risk.project_zones())
    reasons = found["reasons"] + ([] if paths else ["no zone found for this task"])
    # Its size is not known: a normal change, unless the zone is only documentation.
    level = "R2" if found["level"] == "R1" or not paths else found["level"]
    asked = risk.declared(text) or level
    return max(level, asked), reasons + ([f"the task says `Risk: {asked}`"] if asked > level else [])


def _choice(value, accepted):
    """`sonnet` for `sonnet (small task)` or for a full model id."""
    words = re.split(r"[^a-z]+", value.split()[0].lower())
    return next((w for w in (SESSION if w == "session" else w for w in words) if w in accepted), None)


def _wanted(text):
    """({model, effort} written in the task, notes)."""
    wanted, notes = {}, []
    for label, value in _LINE_RE.findall(re.sub(r"[*_`]", "", contracts.visible(text))):
        value = contracts._filled(value)
        if not value:
            continue
        key, accepted = ("effort", EFFORTS) if label == "Effort" else ("model", tuple(MODELS))
        choice = _choice(value, accepted)
        if choice:
            wanted.setdefault(key, choice)
        else:
            notes.append(f"`{label}: {value[:40]}` ignored, accepted: {', '.join(accepted)}")
    return wanted, notes


def _apply(out, wanted):
    """Put the choices of the user in `out`; those that count."""
    ranks = {"model": MODELS, "effort": {e: n for n, e in enumerate(EFFORTS)}}
    kept = {}
    for key, value in wanted.items():
        if out["phase"] in JUDGMENTS and ranks[key][value] < ranks[key][out[key]]:
            out["why"].append(f"`{key.capitalize()}: {value}` of the task not applied: it would weaken this phase")
        else:
            kept[key] = value
            out["why"].append(f"the task says `{key.capitalize()}: {value}`")
    out.update(kept, source="user" if kept else "advice")
    return kept


# --- failures ----------------------------------------------------------------------------------------

def _repeated(failures):
    """Did two attempts fail in the same way? A failure without a description is like no other."""
    seen = [s for f in failures if (s := " ".join(_VARYING_RE.sub(r"\1#", " ".join(f.lower().split())).split()))]
    return len(set(seen)) < len(seen)


def _one_level_up(out, chosen):
    """Next model, else next effort, whatever the user has not chosen; None when nothing is left to raise."""
    if "model" not in chosen and out["model"] != SESSION:
        return {"model": "sonnet" if out["model"] == "haiku" else SESSION}
    if "effort" not in chosen and out["effort"] in EFFORTS[:-2]:  # `max` is for the user to ask
        return {"effort": EFFORTS[EFFORTS.index(out["effort"]) + 1]}
    return None


# --- advice ------------------------------------------------------------------------------------------

def _no_model(out, strategy, why):
    return {**out, "strategy": strategy, "model": None, "effort": None, "fallback": None, "why": [*out["why"], why]}


def advise(phase, risk=None, task=None, failures=(), text=None):
    """{phase, risk, risk_source, strategy, model, effort, source, fallback, why}.

    `strategy`: script, subagent, session or ASK; `source`: `user` when a line of the task was applied;
    `fallback`: model to use if this account does not have `model`. `risk` None: `estimated` from the task.
    `text`: content of the task when the caller has it, else its file is read.
    `failures`: what each failed attempt gave, oldest first. One level up at most; the same one twice: the user decides."""
    name = f"{task.removesuffix('.md')}.md" if task else ""
    hook, notes = crewlib._hook(), []
    if text is None:
        path = config._find(*(f"{folder}/{name}" for folder in config.TASK_FOLDERS)) if name else None
        text = hook._read_task(path) if path else ""
        notes += [f"task not found: {name}"] if name and not path else []
    out = {"phase": phase, "risk": risk, "risk_source": "given", "source": "advice", "fallback": None}
    if risk is None:
        out["risk"], reasons = _estimate(name, text)
        out["risk_source"] = "estimated"
        notes += [f"risk {out['risk']} estimated, nothing is changed yet", *reasons]
    if phase not in TABLE:
        return {**out, "strategy": "session", "model": SESSION, "effort": None,
                "why": [f"unknown phase `{phase}`, stay in the session. Known: {', '.join(PHASES)}", *notes]}
    _, strategy, model, effort, why = next(row for row in reversed(TABLE[phase]) if row[0] <= out["risk"])
    out.update(strategy=strategy, model=model, effort=effort, why=[f"{phase} at {out['risk']}: {why}", *notes])
    if _repeated(failures):
        return _no_model(out, ASK, "the same failure came back: another attempt would repeat it")
    if phase == "classify" and text and not failures:
        section = hook._batch_section(name)
        if section and section["zone_paths"]:
            return _no_model(out, "script", f"already in \"{section['header']}\" with a zone: `start` does the rest")
    wanted, ignored = _wanted(text)
    out["why"] += ignored
    chosen = _apply(out, wanted)
    if failures:
        raised = _one_level_up(out, chosen)
        if raised is None:
            return _no_model(out, ASK, "the attempt failed and nothing is left to raise")
        out.update(raised)
        out["why"].append(f"{len(failures)} failed: one level up"
                          + (", if the model of the session is stronger" if raised.get("model") == SESSION else ""))
    out["fallback"] = None if out["model"] == SESSION else SESSION
    return out


# --- what was advised, what was used -------------------------------------------------------------------

def tables():
    # model NULL: no subagent was advised
    return store.Tables("route", [[
        "CREATE TABLE route_advice(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, session TEXT NOT NULL,"
        " task TEXT NOT NULL, phase TEXT NOT NULL, risk TEXT, model TEXT, effort TEXT, source TEXT NOT NULL)",
        "CREATE INDEX route_advice_last ON route_advice(task, session, phase, id)",
    ]], {"route_advice": "at"})


_LAST = "SELECT risk, model, effort, source FROM route_advice WHERE session = ? AND task = ? AND phase = ? ORDER BY id DESC LIMIT 1"


def record(task, advice, session, at=None):
    """Keep an advice (result of `advise`) for `report`; the same one given again is not repeated. False if it was not kept."""
    from crewlib import events
    if config.get("telemetry") == "off":
        return False
    key = (session, task.removesuffix(".md"), advice["phase"])
    row = tuple(advice[k] for k in ("risk", "model", "effort", "source"))

    def work(db):
        if db.execute(_LAST, key).fetchone() != row:
            db.execute("INSERT INTO route_advice(at, session, task, phase, risk, model, effort, source)"
                       " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (events._now() if at is None else at, *key, *row))

    with store.open(tables, timeout=events.WAIT_SEC) as st:
        return st.read(_LAST, key) == [row] or st.write(work)  # no write lock for a resume


_Used = collections.namedtuple("_Used", "session agent agent_type at model effort")


def _compare(row, used, session_models):
    """(model followed, effort followed), None when nothing tells."""
    models, efforts = {r.model for r in used}, {r.effort for r in used if r.effort}
    if row["model"] is None:
        return not used, None
    if not used:
        return None, None
    if row["model"] == SESSION:  # for the work itself, that is whatever model the session has
        model = None if row["phase"] == "implement" else models <= session_models
    else:
        model = all(row["model"] in m for m in models)
    return model, efforts == {row["effort"]} if efforts else None


def report(root, task=None):
    """{ok, advice}: each advice with the models and efforts seen in the transcripts until the next one for the same
    phase. What several tasks or sessions share is left out, as in the efficiency report."""
    from crewlib import efficiency, events, telemetry
    if not telemetry._enabled():
        return {"ok": True, "state": "off", "advice": []}
    fields = ("at", "session", "task", "phase", "risk", "model", "effort", "source")
    with store.open(tables) as st:
        found = st.read(f"SELECT {', '.join(fields)} FROM route_advice ORDER BY id")
        if found is None:
            return {"ok": False, "error": st.reason}
    if not found:
        return {"ok": True, "advice": []}
    done = telemetry.import_new(root)
    log = events.intervals() if done["ok"] else done
    if not log["ok"]:
        return {"ok": False, "error": log["error"]}
    try:
        with telemetry._reader(root) as (_, rows, project):
            requests = [_Used(*r) for r in rows(
                f"SELECT {', '.join(_Used._fields)} FROM telemetry_request WHERE project = ?"
                " AND session IN (SELECT session FROM route_advice) ORDER BY at", (project,))]
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    works = efficiency._attribute(log["intervals"], requests, (), ())[0]
    out, until = [], {}
    for row in (dict(zip(fields, values)) for values in reversed(found)):
        key = (row["session"], row["task"], row["phase"])
        end, until[key] = until.get(key, float("inf")), row["at"]
        if task and row["task"] != task.removesuffix(".md"):
            continue
        own = [r for r in works[row["task"]].requests if r.session == row["session"]]
        main = [r for r in own if r.agent is None]
        used = [r for r in (main if row["phase"] == "implement" else filter(efficiency._is_reviewer, own))
                if row["at"] <= r.at < end]
        model, effort = _compare(row, used, {r.model for r in main})
        out.append({**{k: row[k] for k in ("task", "session", "phase", "risk", "at", "source")},
                    "advised": {"model": row["model"], "effort": row["effort"]},
                    "used": [{"model": m, "effort": e, "requests": n}
                             for (m, e), n in collections.Counter((r.model, r.effort) for r in used).most_common()],
                    "model_followed": model, "effort_followed": effort})
    return {"ok": True, "advice": out[::-1]}


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py route")
    actions = parser.add_subparsers(dest="action", required=True)
    ask = actions.add_parser("advise", help="model and effort for a phase")
    ask.add_argument("phase", help=", ".join(PHASES))
    ask.add_argument("--risk", choices=("R0", "R1", "R2", "R3", "R4"), help="default: estimated from the task")
    ask.add_argument("--task", help="my-task or my-task.md")
    ask.add_argument("--failure", action="append", default=[], help="what a failed attempt gave; repeat it, oldest first")
    actions.add_parser("report", help="what was advised, and what was used").add_argument("task", nargs="?")
    args = parser.parse_args(argv)
    if args.action == "report":
        return report(crewlib.main_root(), args.task)
    return {"ok": True, **advise(args.phase, args.risk, args.task, args.failure)}
