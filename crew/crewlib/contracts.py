# -*- coding: utf-8 -*-
"""What "done" means for a task, and what proves it (docs/v2/V2_TARGET_ARCHITECTURE.md, D9).

A task names one or more profiles (`Profile: backend, docs`) and proves their criteria under `## Evidence`:

    - tests-pass: PASS — pytest tests/test_api.py: 12 passed

    python crew_tools.py contracts check <task> [--risk R4] [--base <ref>]

The criteria are in `profiles/<name>.md`: `` - `id` (R2: test, review): text ``, mandatory from that risk level.
`crew/CLAUDE_CONTEXT/QUALITY_PROFILES.md` may add some, under a `## <profile>` heading, or ask for one earlier.
This module reads what is written, it runs no check. Whatever it cannot read is a warning, never a refusal.
"""
import argparse
import functools
import pathlib
import re

import crewlib
from crewlib import config

PROFILES = pathlib.Path(__file__).resolve().parent / "profiles"
PROJECT_FILE = "CLAUDE_CONTEXT/QUALITY_PROFILES.md"
KINDS = ("test", "command", "screenshot", "measure", "review", "user")
# From the worst to the best: of two lines for the same criterion, the first of this order is kept.
STATUSES = ("FAIL", "BLOCKED", "NOT RUN", "REQUIRES USER VALIDATION", "PASS", "NOT APPLICABLE")
NEED_PROOF = ("PASS", "NOT APPLICABLE")  # without a proof or a reason: NOT RUN

# These run on lines whose spaces are collapsed (`_flat`): no two neighbours may match the same characters.
_BULLET = r"(?:[-*+]|\d{1,3}[.)]) (?:\[[ xX]\] )?"
_PROFILE_RE = re.compile(r"(?:^|[·|]) ?(?:[-*+] )?[*_]{0,3}Profiles?[*_]{0,3} ?:[*_]{0,3}([^·|]*)", re.IGNORECASE)
_OVERRIDE_RE = re.compile(r"(?:[-*+] )?[*_]{0,3}Evidence override[*_]{0,3} ?:[*_]{0,3}(.*)", re.IGNORECASE)
_ITEM_RE = re.compile(_BULLET + r"[`*]{0,3}(\w+(?:-\w+)*)[`*]{0,3} ?(?:[:—–]|-{1,3}(?= ))[`*]{0,3} ?(.*)")
_STATUS_RE = re.compile(rf"[`*]{{0,3}}({'|'.join(STATUSES)})[`*]{{0,3}}"
                        r"(?:\.?|(?: ?[—–:,;→]| -{1,3}(?= |$))\*{0,3} ?(.*)| ?(\(.*))", re.IGNORECASE)
_EVIDENCE_RE = re.compile(r"(?:\d+[.)]? )?evidence(?: ?\(.*\))?", re.IGNORECASE)
_FIRST_WORD_RE = re.compile(rf"(?:{_BULLET})?[`*]{{0,3}}(\w+(?:-\w+)*)")
_STATUS_WORD_RE = re.compile(rf"\b(?:{'|'.join(STATUSES)})\b")
_FENCE_RE = re.compile(r"(`{3,}(?=[^`]*$)|~{3,})")
_CODE_OR_COMMENT_RE = re.compile(r"`+|<!--")
_CRITERION_RE = re.compile(rf"\s*[-*]\s+`([\w-]+)`\s*\((R[1-4])\s*:\s*({'|'.join(KINDS)})((?:\s*,\s*(?:{'|'.join(KINDS)}))*)\)"
                           r"\s*:\s*(\S.*)")


# --- criteria --------------------------------------------------------------------------------------

def profile_names():
    return sorted(p.stem for p in PROFILES.glob("*.md"))


def parse_criteria(text, source):
    """({id: {from, kinds, text}}, warnings) of the list of a profile; a line that is not a criterion is reported."""
    rows, warnings = {}, []
    for line in text.splitlines():
        match = _CRITERION_RE.fullmatch(line)
        if match:
            rows[match[1]] = {"from": match[2], "kinds": re.findall(r"\w+", match[3] + match[4]), "text": match[5].strip()}
        elif re.match(r"\s*[-*]\s", line):
            warnings.append(f"{source}: line ignored, expected - `id` (R1..R4: {'|'.join(KINDS)}): text. Got: {line.strip()[:80]}")
    return rows, warnings


def _project_sections():
    """({profile: text}, warnings) of the project's own file."""
    path = config._find(PROJECT_FILE)
    if path is None:
        return {}, []
    try:
        text = visible(path.read_text(encoding="utf-8-sig", errors="replace"))
    except OSError as exc:
        return {}, [f"{path.name} cannot be read, ignored: {exc}"]
    parts = re.split(r"^##[ \t]+(.*?)[ \t]*$", text, flags=re.MULTILINE)
    sections, warnings, known = {}, [], profile_names()
    for title, body in zip(parts[1::2], parts[2::2]):
        name = title.strip("`* ").lower()
        if name in known:
            sections[name] = sections.get(name, "") + body
        else:
            warnings.append(f"{path.name}: unknown profile `{title}` ignored, valid: {', '.join(known)}")
    return sections, warnings


def criteria(names):
    """({id: {from, kinds, text}}, warnings) of these profiles plus the project's additions. An id met again
    is one criterion, asked from the lowest of its levels: nothing makes a criterion optional."""
    rows, (sections, warnings) = {}, _project_sections()
    for name in names:
        try:
            shipped, notes = parse_criteria((PROFILES / f"{name}.md").read_text(encoding="utf-8"), f"profile {name}")
        except (OSError, UnicodeError) as exc:
            shipped, notes = {}, [f"profile {name} cannot be read, its criteria are not checked: {exc}"]
        added, more = parse_criteria(sections.get(name, ""), pathlib.PurePath(PROJECT_FILE).name)
        warnings += notes + more
        warnings += [f"{pathlib.PurePath(PROJECT_FILE).name}: `{cid}` stays mandatory from {shipped[cid]['from']}"
                     for cid, row in added.items() if cid in shipped and row["from"] > shipped[cid]["from"]]
        for cid, row in [*shipped.items(), *added.items()]:
            known = rows.setdefault(cid, row)
            rows[cid] = {**known, "from": min(known["from"], row["from"])}
    return rows, warnings


# --- the task file ---------------------------------------------------------------------------------

def _flat(line):
    return " ".join(line.split())


@functools.lru_cache(maxsize=2)  # the task, and the project file read in between
def _scan(text):
    """[(line, is it in a code block)] without the comments, and whether the last code block is closed.
    A comment mark inside `code` is text, and so is one that nothing closes."""
    lines = text.splitlines()
    last_close = max((n for n, line in enumerate(lines) if "-->" in line), default=-1)
    out, fence, comment = [], "", False
    for number, line in enumerate(lines):
        bare = line.strip()
        if fence:
            if len(bare) >= len(fence) and not bare.strip(fence[0]):
                fence = ""
            else:
                out.append((line, True))
            continue
        opening = None if comment else _FENCE_RE.match(re.sub("^" + _BULLET, "", bare))
        if opening:
            fence = opening[1]
            continue
        kept, pos, closing = "", 0, line.rfind("-->")
        ticks = {} if comment or "`" not in line else {m[0]: m.start() for m in re.finditer(r"`+", line)}
        while pos < len(line):
            if comment:
                end = line.find("-->", pos)
                comment, pos = end < 0, len(line) if end < 0 else end + 3
                continue
            mark = _CODE_OR_COMMENT_RE.search(line, pos)
            kept += line[pos:mark.start() if mark else None]
            if not mark:
                break
            pos = mark.end()
            if mark[0] != "<!--":
                if ticks.get(mark[0], -1) >= pos:  # closed further on this line
                    pos = re.compile(rf"(?<!`){mark[0]}(?!`)").search(line, pos).end()
                kept += line[mark.start():pos]
            elif number < last_close or closing >= pos:
                comment = True
            else:
                kept += mark[0]
        out.append((kept, False))
    return out, not fence


def visible(text):
    """Text without its comments and code blocks: an example is not a declaration."""
    return "\n".join(line for line, code in _scan(text)[0] if not code)


def _filled(value):
    """`value`, or "" for a placeholder (`n/a`, `—`, `<proof>`)."""
    bare = value.strip(" \t`*_.")
    return "" if bare.lower() in crewlib._hook()._EMPTY_SPEC or re.fullmatch(r"<[^<>]*>", bare) else value.strip()


def profiles(text):
    """Names on the `Profile:` lines of a `visible` text, known or not, in order. A sentence gives its first word only."""
    names, known = [], profile_names()
    for line in text.splitlines():
        for value in _PROFILE_RE.findall(_flat(line)):
            value = re.split(r" [—–-] |\. ", re.sub(r"\([^()]*\)", " ", value))[0]
            found = [n.strip("`*_.").lower() for n in re.split(r"[\s,;+/&]+|\band\b", value) if _filled(n)]
            prose = len(value.split()) > 2 and not re.search(r"[,;+/&]", value) and found and found[0] not in known
            names += found[:1] if prose else found
    return list(dict.fromkeys(names))


def _declared(text):
    """(profiles that exist, other names) of a task."""
    names, known = profiles(visible(text)), profile_names()
    return [n for n in names if n in known], [n for n in names if n not in known]


def evidence_lines(text, known=()):
    """([{id, status, proof, written}], lines not counted) of the `## Evidence` section, sub-headings included.
    `status` is None when the word is not one of STATUSES. What is indented under an item, code block included,
    is its proof, unless it gives the status of a `known` criterion."""
    rows, unread, section, indent = [], [], 0, 0
    for line, code in _scan(text)[0]:
        flat = _flat(line)
        heading = None if code else re.match(r"(#{1,6}) ", flat)
        if heading:
            level = len(heading[1])
            if _EVIDENCE_RE.fullmatch(flat.strip("#*_: ")):
                section = level
            elif level <= section:
                section = 0
            continue
        if not section or not flat:
            continue
        if code:
            if rows:
                rows[-1]["proof"] += " " + flat
            continue
        line = line.expandtabs(4)
        depth = len(line) - len(line.lstrip())
        item = _ITEM_RE.fullmatch(flat)
        status = item and _STATUS_RE.fullmatch(item[2])
        nested = rows and depth > indent + 1
        first = _FIRST_WORD_RE.match(flat)
        if nested and not (item and item[1] in known and (status or _STATUS_WORD_RE.search(flat))):
            rows[-1]["proof"] += " " + re.sub(r"^[-*+] ", "", flat)
            if (status and status[1].upper() in ("FAIL", "BLOCKED", "NOT RUN")
                    or first and first[1] in known and _STATUS_WORD_RE.search(flat)):
                unread.append(flat)
        elif item:
            indent = depth if depth <= indent + 1 or not rows else indent
            rows.append({"id": item[1], "status": status[1].upper() if status else None,
                         "proof": (status[2] or status[3] or "") if status else "", "written": item[2]})
        elif re.match(_BULLET, flat) or _STATUS_WORD_RE.search(flat):
            unread.append(flat)
    for row in rows:
        row["proof"] = _filled(row["proof"])
        if row["proof"].strip(" `*.").upper() in STATUSES:  # "PASS / FAIL" in another form: nothing chosen
            row["proof"] = ""
    return rows, unread


def _unknown_profile(names):
    return f"unknown profile: {', '.join(names)}. Valid: {', '.join(profile_names())}"


def _unknown_status(row):
    return f"`{row['id']}`: unknown status `{row['written'][:40]}`, taken as NOT RUN. Valid: {', '.join(STATUSES)}"


def _unread_line(line):
    return f"evidence line not counted, expected `- <criterion>: <STATUS> — <proof>`. Got: {line[:80]}"


def _not_for_user(status, row):
    return status == "REQUIRES USER VALIDATION" and "user" not in row["kinds"]


def _statuses(lines, rows):
    """({criterion id: status that counts}, ids of no criterion, warnings)."""
    found, unknown, warnings = {}, [], []
    for line in lines:
        cid, status = line["id"], line["status"]
        if cid not in rows:
            unknown.append(cid)
            continue
        if status is None:
            warnings.append(_unknown_status(line))
        elif status in NEED_PROOF and not line["proof"]:
            warnings.append(f"`{cid}`: {status} without a proof or a reason, taken as NOT RUN")
            status = None
        elif _not_for_user(status, rows[cid]):
            warnings.append(f"`{cid}` does not accept a user validation as evidence, expected: {', '.join(rows[cid]['kinds'])}")
        status = status or "NOT RUN"
        if cid in found:
            warnings.append(f"`{cid}` has more than one line, the worst status counts")
            status = min(status, found[cid], key=STATUSES.index)
        found[cid] = status
    if unknown:
        warnings.append(f"no such criterion in the profiles of the task: {', '.join(unknown)}")
    return found, unknown, warnings


def evaluate(text, level):
    """State of the evidence of a task at this risk level. `blocking`: a mandatory criterion is `FAIL`, or, at R4,
    `BLOCKED`, `NOT RUN`, without a line or left to the user when it does not accept that, and the user has not decided otherwise (`Evidence override: <reason>`)."""
    names, bad = _declared(text)
    warnings = [_unknown_profile(bad)] if bad else []
    if level == "R4" and not names:
        warnings.append(f"R4 without a usable `Profile:` line: nothing says what must be proved. Valid: {', '.join(profile_names())}")
    rows, notes = criteria(names) if names else ({}, [])
    lines, unread = evidence_lines(text, rows) if names else ([], [])
    found, unknown, more = _statuses(lines, rows)
    warnings += notes + more + [_unread_line(line) for line in unread]
    if names and not _scan(text)[1]:
        warnings.append("a code block is never closed: everything after it is ignored")
    if level == "R4" and names and not {"failure", "rollback"} & rows.keys():
        warnings.append(f"R4 with the profile `{', '.join(names)}` only: no failure or rollback evidence is asked, add the profile of the code")
    required = [cid for cid, row in rows.items() if row["from"] <= level]
    refused = ("FAIL", "BLOCKED", "NOT RUN", None) if level == "R4" else ("FAIL",)
    unmet = [cid for cid in required if found.get(cid) in refused or level == "R4"
             and _not_for_user(found[cid], rows[cid])]

    override = None
    written = [m[1] for m in map(_OVERRIDE_RE.fullmatch, map(_flat, visible(text).splitlines())) if m]
    if written:
        override = next((r for r in map(_filled, written) if r.lower().strip("`*_. ") not in ("", "no", "non")), None)
        if override is None:
            warnings.append("`Evidence override:` without a reason, ignored")
    history = f"Evidence override: {override} (not proved: {', '.join(unmet)})" if override and unmet else None
    if history:
        warnings.append("closure allowed by `Evidence override:`: copy `history_line` into the HISTORY entry")

    def having(status):
        return [cid for cid in rows if found.get(cid) == status]
    return {"profiles": names, "required": required, "missing": [cid for cid in required if cid not in found],
            "not_run": having("NOT RUN"), "blocked": having("BLOCKED"), "failed": having("FAIL"),
            "user_validation": having("REQUIRES USER VALIDATION"), "unknown": unknown,
            "override": override, "history_line": history, "blocking": bool(unmet) and override is None,
            "warnings": warnings}


def lint(text):
    """[(code, detail)] for `lint`: names that nothing recognizes. Without a profile, `## Evidence` is free text."""
    names, bad = _declared(text)
    found = [("unknown_profile", _unknown_profile(bad))] if bad else []
    if names or bad:
        rows, unread = evidence_lines(text, criteria(names)[0])
        found += [("unknown_status", _unknown_status(row)) for row in rows if row["status"] is None]
        found += [("evidence_unread", _unread_line(line)) for line in unread]
    return found


# --- command ---------------------------------------------------------------------------------------

def check(task, risk=None, base=None):
    """`evaluate` for a task in progress, at the level of its closure unless `risk` is given, plus its criteria."""
    hook = crewlib._hook()
    name = f"{task.removesuffix('.md')}.md"
    path = hook._find_current_task(name)
    if path is None:
        return {"ok": False, "error": f"no task {name} in crew/CURRENT_TASKS"}
    if risk:
        out = evaluate(hook._read_task(path), risk)
    else:
        closure = hook.close_pre(name, base)
        if not closure["ok"]:
            return closure
        risk, out = closure["risk"], closure["evidence"]
    return {"ok": True, "task": name, "risk": risk, **out, "criteria": criteria(out["profiles"])[0]}


def cli(argv):
    from crewlib.risk import LEVELS  # here: a broken risk.py may not disable `evaluate`
    parser = argparse.ArgumentParser(prog="crew_tools.py contracts")
    command = parser.add_subparsers(dest="command", required=True).add_parser("check")
    command.add_argument("task", help="task in progress: my-task or my-task.md")
    command.add_argument("--risk", choices=LEVELS, help="level to check for (default: the one of the current diff)")
    command.add_argument("--base", help="diff base, as in `close --phase pre`")
    args = parser.parse_args(argv)
    return check(args.task, args.risk, args.base)
