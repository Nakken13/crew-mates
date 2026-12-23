# -*- coding: utf-8 -*-
"""Risk level of a change, R0 to R4 (docs/v2/V2_TARGET_ARCHITECTURE.md, D8).

The size rules of `crew_hook.py` (`_close_size`) are the base and stay there: they must work without
this package. This module only raises: project's `Risky zones:`, content of the added code lines, `Risk:`
line of the task. Heuristics on text, no parsing of the language; a doubt raises the level.
"""
import concurrent.futures
import re
import unicodedata

import crewlib
from crewlib import config

LEVELS = ("R0", "R1", "R2", "R3", "R4")
DEPTHS = {"R0": "quick", "R1": "quick", "R2": "standard", "R3": "standard", "R4": "deep"}
MAX_LINES = 20000           # changed lines: above, the content is not read
MAX_FILE_BYTES = 2_000_000
MAX_LINE_CHARS = 1000       # longer: minified or data, not read
SHOWN = 5                   # reasons per rule

# --- project's risky zones ---------------------------------------------------------------------

_ZONES_RE = re.compile(r"^[ \t]*(?:[-*][ \t]+)?[*_]*(?:Risky zones|Zones risquées)[*_]*[ \t]*:[*_]*[ \t]*"
                       r"(\S.*|(?:\n?(?:\n[ \t]*[-*][ \t].*)+)?)", re.MULTILINE | re.IGNORECASE)  # on the line, or a list below it
_NOT_FILLED_RE = re.compile(r"\(?\s*(?:none|aucune?)(?:\s+[\w-]+){0,3}\s*\)?\.?", re.IGNORECASE)  # "(none filled in)"
# Words too common in file names to designate a zone (English and French).
_GENERIC = set("""
    the and for with from into over under that this must can not any all every each never always other between when only
    data code file files user users real time app src lib test tests page pages form text content output input action
    actions rule rules number numbers published correct silent break breaks regression missed loses loss rate request
    requests index main common core base util utils helper helpers type types item items list view views tool tools
    les des une aux par pour avec sans dans sur jamais toujours entre tout tous toute toutes chaque cas fois
    donnees fichier fichiers utilisateur utilisateurs temps reel cote issus faite deux
""".split())


def _stem(word):
    """Same result for the singular and the plural: tax/taxes, cache/caches, cookie/cookies, currency/currencies."""
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    if len(word) > 3 and word.endswith("e"):
        word = word[:-1]
    return word[:-1] + "i" if len(word) > 3 and word.endswith("y") else word


def _words(text):
    """{stem: word} of a text or of a path: no accent, no case, camelCase split."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", plain).lower()
    return {_stem(w): w for w in re.findall(r"[a-z0-9]+", split) if len(w) > 2 and w not in _GENERIC}


def parse_zones(text):
    """{paths, words} of the `Risky zones:` line of TESTS_POLICY.md; empty when it is not filled in."""
    match = _ZONES_RE.search(text)
    value = match[1].strip() if match else ""
    if _NOT_FILLED_RE.fullmatch(value):
        return {"paths": [], "words": {}}
    quoted = [q.strip().replace("\\", "/").removeprefix("./").strip("/") for q in re.findall(r"`([^`]+)`", value)]
    return {"paths": [q for q in quoted if q], "words": _words(re.sub(r"`[^`]*`", " ", value))}


def project_zones():
    """`parse_zones` of the project's TESTS_POLICY.md."""
    hook = crewlib._hook()
    return parse_zones(next((t for root in (hook.ROOT, hook.MAIN_ROOT)
                             if (t := hook._read_task(root / "crew" / "CLAUDE_CONTEXT" / "TESTS_POLICY.md"))), ""))


def _in_zone(path, zone):
    """`zone`: folder, file or glob from the root; a bare name (`pricing.py`) matches in any folder."""
    hook = crewlib._hook()
    for concrete in hook._expand_brace_glob(zone):
        concrete = concrete.strip("/")
        if path == concrete or path.startswith(concrete + "/"):  # first: `[id]` in a folder name is not a pattern
            return True
        anywhere = "/" not in concrete or concrete.startswith("**/")
        concrete = concrete.removeprefix("**/")
        if any(hook._path_matches_zone(path, c) for c in (concrete, "*/" + concrete)[:1 + anywhere]):
            return True
    return False


# --- content of the added lines ------------------------------------------------------------------

_MONEY = (r"(?:price|amount|discount|refund|invoice|montant|remise|(?-i:(?:(?<![a-zA-Z])(?:tax|vat|fee|prix|tva)"
          r"|Tax|Vat|Fee|Prix|(?<![A-Z])(?:TAX|VAT|FEE|TVA))(?:es|s)?(?![a-z])))")
_ROUND = (r"(?:tofixed|quantize|(?-i:(?:(?<![a-zA-Z])(?:round|ceil|floor)|Round|Ceil|Floor|(?<![A-Z])(?:ROUND|CEIL|FLOOR))"
          r"(?![a-z])))")
_STATEMENT_END_RE = re.compile(
    r";|\b(?:SELECT|INSERT|UPDATE|DELETE|DROP|CREATE|ALTER)\b"
    # a string that closes, unless the next line goes on with another piece of it
    r"|[\"'`]\s*[),;]|[\"'`][ \t]*\n(?!\s*(?:[a-z]{0,2}[\"'`]|\+|\.|\|\|))", re.IGNORECASE)


def _where_follows(line, end, rows, following):
    """Does the statement whose table name ends at `end` have a WHERE, on this line or on the next added ones,
    from the number `following`?"""
    rest = line[end - (line[end - 1] in "\"'`"):]
    for n in range(following, following + 30):
        if n not in rows:
            break
        rest += "\n" + rows[n]
    return re.search(r"\bWHERE\b", _STATEMENT_END_RE.split(rest + "\n", maxsplit=1)[0], re.IGNORECASE) is not None


# (level, label, regex, where, exception or None). "raw" is searched with the strings (SQL lives in them), "code" without them.
SIGNALS = [(level, label, re.compile(pattern, re.IGNORECASE), where, unless[0] if unless else None)
           for level, label, pattern, where, *unless in (
    ("R4", "destructive SQL",
     r"\bDROP\s+(?:TABLE|DATABASE|SCHEMA|COLUMN)\b|\bTRUNCATE\s+TABLE\b|(?-i:\bTRUNCATE\s+\w)", "raw"),
    ("R4", "SQL DELETE without WHERE", r"\bDELETE\s+FROM\s+[\w.\"`\[\]{}$]+", "raw", _where_follows),
    ("R3", "SQL schema change", r"\bALTER\s+(?:TABLE|DATABASE|SCHEMA|ROLE|USER)\b"
     r"|\bDROP\s+(?:INDEX|VIEW|TRIGGER|FUNCTION|CONSTRAINT|POLICY|ROLE|USER)\b", "raw"),
    ("R3", "permission or role check",
     r"\b(?:has|check|require|user)_?(?:perm(?:ission)?s?|roles?|access)\b|\bis_?(?:admin|superuser|staff|owner)\b"
     r"|\bis_?authenticated\b|\bcan_?access\b|\b(?:login|permission)_required\b|\brequire_?(?:auth|login|admin)\b"
     r"|\bauthori[sz]ed?\b|\bpermission_classes\b|\broles?\s*(?:[!=]==?|\bin\b)|\b(?:user|session|account|member)\.role\b|\.roles\b", "code"),
    ("R3", "permission or role check", r"\b(?:user|session|account|member)\w*\[[\"']roles?[\"']\]", "raw"),
    ("R3", "token, password or crypto",
     r"(?:access|refresh|auth|api|csrf|session|bearer)_?token|reset_?token(?!s)"
     r"|(?:verify|decode|sign|issue|revoke|validate)_?token"
     r"|passw(?:or)?d|passphrase|(?:secret|api|private|encryption)_?key|\bjwt\b|\bhmac\b|\b(?:bcrypt|argon2|scrypt)\b"
     r"|pbkdf2|\b(?:en|de)crypt|\bcrypto\s*\.", "code"),
    ("R3", "lock, thread or transaction",
     r"\bthreading\s*\.|\bThread(?:PoolExecutor)?\s*\(|\b[RW]*Lock\s*\(|\bmutex|\bO_EXCL\b|\.acquire\s*\("
     r"|\bsemaphore|\btransaction\b|\.atomic\b|\.(?:commit|rollback)\s*\(", "code"),
    ("R3", "lock, thread or transaction",
     r"\bBEGIN\s+(?:IMMEDIATE|EXCLUSIVE|TRANSACTION)\b|\bFOR\s+UPDATE\b", "raw"),
    ("R3", "shell execution",
     r"\bsubprocess\b|\bPopen\s*\(|\bcreate_subprocess_\w+|\bos\s*\.\s*(?:system|popen)\b|\bexec\.Command\w*\s*\("
     r"|\b(?:exec|spawn)(?:File)?Sync\b|\bexecFile\b|(?<![\w.])(?:eval|exec|spawn)\s*\(|\bInvoke-Expression\b"
     r"|\bshell\s*=\s*True\b", "code"),
    ("R3", "shell execution", r"[\"'](?:node:)?child_process[\"']|(?<![\w.])eval\s+[\"']?\$", "raw"),
    # One search from the start of the line: "A.*B|B.*A" takes quadratic time.
    ("R3", "price or amount rounding", f"^(?=.*{_ROUND}).*?{_MONEY}", "code"),
)]

_DATA_EXT = {".json", ".yml", ".yaml", ".toml", ".css", ".scss", ".html"}  # code for the size, no logic in it
_GENERATED_PATH_RE = re.compile(r"(^|/)(dist|build|vendor|node_modules|__generated__|generated)/|\.min\.\w+$"
                                r"|[._]generated\.\w+$|_pb2\.py$|\.g\.dart$")
_GENERATED_MARK_RE = re.compile(r"^\s*(?:#|//|/?\*|--|<!--).*(?:@generated\b|\bDO NOT EDIT\b|\bauto-?generated\b)",
                                re.MULTILINE | re.IGNORECASE)
_JS_EXT = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".vue", ".svelte"}
_STRING = r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`"
_STRING_RE = re.compile(r"(?P<prefix>\b[a-zA-Z]{1,2})?(?P<text>" + _STRING + ")")
_C_BLOCK = (r"/\*", "*/")
# extension: (start of a line comment, (start of a block comment, its end))
_COMMENTS = {".py": ("#", None), ".rb": ("#", None), ".sh": (r"(?<!\S)#", None), ".ps1": (r"(?<!\S)#", ("<#", "#>")),
             ".php": ("//|#", _C_BLOCK), ".sql": ("--", _C_BLOCK), ".lua": ("--", (r"--\[\[", "]]"))}
# A regex literal of JavaScript: may hold "/*" or quotes. Only where a value is expected, else "/" is a division.
_JS_REGEX = (r"(?P<regex>(?:^|[(,=:\[!&|?{};>]|\breturn\b)\s*/(?![/*])(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\[])+/)")
_SIGNATURE_RE = re.compile(r"(?:async\s+def|def|class)\b.*:|.*\)\s*(?:->.*)?:")  # last line of a `def` or `class`


def _tokens(ext):
    """(regex, end of a block comment). Whichever starts first on the line wins: "/*" may be in a string or in
    a line comment, "//" in a string."""
    line, block = _COMMENTS.get(ext, ("//", _C_BLOCK))
    parts = [r"(?P<triple>\"\"\"|''')"] if ext == ".py" else []
    parts += [_JS_REGEX] if ext in _JS_EXT else []
    parts += [f"(?P<block>{block[0]})"] if block else []
    parts += [f"(?P<string>{_STRING})", f"(?P<comment>{line})"]
    parts += ["(?P<template>`)"] if ext in _JS_EXT or ext == ".go" else []  # not closed on its line
    return re.compile("|".join(parts)), block and block[1]


def _without_strings(line):
    """Strings emptied, except the code inside an f-string or a template literal."""
    def keep(match):
        prefix, text = match["prefix"] or "", match["text"]
        if "f" in prefix.lower() or text[0] == "`":
            return " " + " ".join(re.findall(r"\{([^{}]*)\}", text)) + " "
        return prefix + '""'
    return _STRING_RE.sub(keep, line)


def without_comments(text, ext):
    """Lines of a source file with comments and Python docstrings emptied, line numbers kept. Lines longer than
    MAX_LINE_CHARS are emptied too."""
    token, block_end = _tokens(ext)
    out, previous, start, absent = [], None, 0, set()
    closing = dropped = None  # end of the open comment or string, and whether its text is dropped
    for line in text.split("\n"):
        kept, pos = "", 0
        if len(line) > MAX_LINE_CHARS and closing and closing in line:
            closing = None
        while pos < len(line) <= MAX_LINE_CHARS:
            if closing:
                end = line.find(closing, pos)
                stop = len(line) if end < 0 else end + len(closing)
                kept += "" if dropped else line[pos:stop]
                closing, pos = closing if end < 0 else None, stop
                continue
            match = token.search(line, pos)
            kept += line[pos:match.start() if match else None]
            if not match or match.lastgroup == "comment":
                break
            pos = match.end()
            if match.lastgroup in ("string", "regex"):
                kept += match[0]
                continue
            end = block_end if match.lastgroup == "block" else match[0]
            if end in absent or text.find(end, start + pos) < 0:  # never closed: it was something else, hide nothing
                absent.add(end)
                kept += match[0]
                continue
            closing = end
            dropped = match.lastgroup == "block" or match.lastgroup == "triple" and kept.strip() in ("", "r", "u") and (
                previous is None or _SIGNATURE_RE.fullmatch(previous) is not None)
            kept += " " if dropped else match[0]
        start += len(line) + 1
        previous = kept.strip() or previous
        out.append(kept)
    return out


def _has_content(path):
    """Is the content of this file read? Never tests, docs, data or generated files."""
    ext = "." + path.rsplit(".", 1)[-1].lower()
    return crewlib._hook()._close_kind(path) == "code" and ext not in _DATA_EXT and not _GENERATED_PATH_RE.search(path)


def _added_numbers(diff):
    """({path: added line numbers}, binary paths) of a `git diff -U0`."""
    added, binary, path, left = {}, [], None, 0
    for line in diff.split("\n"):
        if left:  # inside a hunk: a line may look like a header
            left -= not line.startswith("\\")
        elif line.startswith("+++ "):
            name = line[4:].rstrip("\t")
            path = name[2:] if name.startswith("b/") else None
        elif line.startswith("Binary files "):
            binary.append(line[len("Binary files "):].removesuffix(" differ").split(" and ")[-1].removeprefix("b/"))
        elif path and (m := re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)):
            old, start, new = int(m[1] or 1), int(m[2]), int(m[3] or 1)
            added.setdefault(path, []).extend(range(start, start + new))
            left = old + new
    return added, binary


def start_diff(ref):
    """Function that returns the text of the diff since `ref`, None if unavailable. Git starts now, next to the
    other Git calls of the pre-phase: one more process in a row costs more than all the rest of this module."""
    return concurrent.futures.ThreadPoolExecutor(1).submit(
        crewlib._hook()._git_out, "diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv",
        "--inter-hunk-context=0", "--src-prefix=a/", "--dst-prefix=b/", ref or "HEAD", "--").result


def added_lines(get_diff, changes):
    """({path: {line number: text without comments}}, notes): code added in the working tree. `get_diff`: see
    `start_diff`; `changes`: {path: changed lines}, as counted for the size. What is not read is in `notes`."""
    hook = crewlib._hook()
    wanted = [p for p, n in changes.items() if n and _has_content(p)]
    if sum(changes[p] for p in wanted) > MAX_LINES:
        return {}, [f"content not read: more than {MAX_LINES} changed code lines, size and path rules only"]
    diff = get_diff()
    if diff is None:
        return {}, ["content not read: diff unavailable, size and path rules only"]
    numbers, binary = _added_numbers(diff)
    lines, unread, long_lines = {}, list(binary), []
    for path in wanted:
        if path in binary:
            continue
        full = hook.ROOT / path
        try:
            if full.is_symlink() or not full.is_file():
                continue  # deleted
            raw = full.read_bytes() if full.stat().st_size <= MAX_FILE_BYTES else b"\0"
        except OSError:
            raw = b"\0"
        if b"\0" in raw:
            unread.append(path)
            continue
        text = raw.decode("utf-8-sig", "replace")
        if _GENERATED_MARK_RE.search("\n".join(text.split("\n", 5)[:5])):
            continue
        clean = without_comments(text, full.suffix.lower())
        rows = numbers.get(path, range(1, len(clean) + 1))  # not in the diff: untracked, all of it is new
        lines[path] = {n: clean[n - 1] for n in rows if n <= len(clean)}
        raw_lines = text.split("\n")
        long_lines += [f"{path}:{n}" for n in lines[path] if len(raw_lines[n - 1]) > MAX_LINE_CHARS]
    return lines, [f"{why}, size and path rules only: {hook._fmt_list(names)}" for why, names in (
        ("content not read (binary, too big or unreadable)", unread),
        (f"line not read (more than {MAX_LINE_CHARS} characters)", long_lines)) if names]


def content_signals(lines):
    """[(level, label, path, line number, matched text)], at most one per signal and file."""
    found = []
    for path, rows in sorted(lines.items()):
        seen = set()
        for number, line in sorted(rows.items()):
            if not line.strip():
                continue
            following = number + 1
            if line.rstrip().endswith("("):  # a call goes on with its first argument
                line += rows.get(following, "")
                following += 1
            code = _without_strings(line)
            for level, label, regex, where, unless in SIGNALS:
                match = label not in seen and regex.search(line if where == "raw" else code)
                if match and not (unless and unless(line, match.end(), rows, following)):
                    seen.add(label)
                    found.append((level, label, path, number, match[0].strip()[-40:]))
    return found


# --- level -----------------------------------------------------------------------------------------

def _base_level(size, files):
    """Level of the size rules. Deep because of the number of lines alone is R3: big, not dangerous by nature."""
    hook = crewlib._hook()
    if any(hook._is_sensitive(f) for f in files):
        return "R4"
    if size != "quick":
        return "R3" if size == "deep" else "R2"
    return "R1" if any(hook._close_kind(f) != "doc" for f in files) else "R0"


def assess(changes, added=None, zones=None):
    """{level, depth, reasons} of {path: changed lines}. `added`: see `added_lines`; `zones`: see `parse_zones`.
    `depth` is never below the size rules."""
    hook = crewlib._hook()
    size, _, reasons, files = hook._close_size(changes)
    levels, reasons = [_base_level(size, files)], list(reasons)
    zones = zones or {"paths": [], "words": {}}
    hits = []
    for path in files:
        kind = hook._close_kind(path)
        if kind == "doc":
            continue
        zone = next((z for z in zones["paths"] if _in_zone(path, z)), None)
        if zone:
            hits.append(f"risky zone `{zone}`: {path}")
            continue
        stems = set() if kind == "test" else _words(path).keys() & zones["words"].keys()
        if stems:
            hits.append(f"risky zone word \"{zones['words'][min(stems)]}\" in the path: {path}")
    signals = sorted(content_signals(added) if added else [], key=lambda s: s[0], reverse=True)
    levels += ["R3"] * bool(hits) + [s[0] for s in signals]
    hits_shown = [f"{level} {label}: {path}:{number} `{text}`" for level, label, path, number, text in signals]
    for group in (hits, hits_shown):
        reasons += group[:SHOWN] + ([f"... and {len(group) - SHOWN} more"] if len(group) > SHOWN else [])
    level = max(levels)
    return {"level": level, "depth": max(size, DEPTHS[level], key=hook._SIZE_RANK.get), "reasons": reasons}


_DECLARED_RE = re.compile(r"(?:^|·)[ \t]*(?:[-*][ \t]+)?(?:Risk|Risque)[ \t]*:[ \t]*(R[0-4])\b", re.MULTILINE)


def declared(text):
    """Level of the `Risk: R0..R4` line of a task (alone or in its `·` header), None without one."""
    match = _DECLARED_RE.search(re.sub(r"[*_`]", "", text))
    return match[1] if match else None


def review(changes, size, get_diff, task, text):
    """{level, depth, reasons, raised} for `close_pre`: `assess` plus what the project and the task ask for.
    `size`: result of the size rules; `changes` None: no usable Git. `raised`: why `depth` is above the size rules, if it is."""
    hook = crewlib._hook()
    if changes is None:
        out = {"level": "R2", "depth": size, "reasons": ["no-git: diff unavailable"]}
    else:
        zones = project_zones()
        try:
            lines, notes = added_lines(get_diff, changes)
            out = assess(changes, lines, zones)
        except Exception as e:  # reading the content may not cancel the zones, the `Risk:` line and the floor
            out, notes = assess(changes, None, zones), [f"content not read ({type(e).__name__}: {e})"]
        out["reasons"] += notes
    asked = declared(text)
    if asked and asked > out["level"]:
        out["level"] = asked
        out["reasons"].append(f"the task says `Risk: {asked}`")
    rank = hook._SIZE_RANK.get
    out["depth"] = max(out["depth"], DEPTHS[out["level"]], key=rank)
    raised = [f"risk {out['level']}, see risk_reasons"] if rank(out["depth"]) > rank(size) else []
    floor = config.get("review_floor", task)
    if rank(floor) > rank(out["depth"]):
        out["depth"] = floor
        raised.append(f"review_floor : {floor}")
    return {**out, "raised": raised}
