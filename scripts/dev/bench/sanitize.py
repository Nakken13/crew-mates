# -*- coding: utf-8 -*-
"""Make a recorded transcript safe to keep: `python sanitize.py <in.jsonl> <out.jsonl>`.

Keeps the structure, the sizes, the gaps between lines, the token counts and the links between ids. Every other string becomes a
hash of the same length, salted by a key that is thrown away: equal texts stay equal in one trace, nothing can be looked up.
What is kept is a list of what is known to be harmless, never a list of what to remove. A command only keeps the name the
collector gives it (`pytest`, `git status`). Read the output before adding it to the repository.
"""
import argparse
import datetime
import json
import pathlib
import re
import secrets
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "crew"))
from crewlib import commands, telemetry  # noqa: E402

EPOCH = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
KEYS = set("""type subtype timestamp sessionId version uuid parentUuid cwd gitBranch isSidechain agentId effort message id role model content usage
cache_creation ephemeral_1h_input_tokens
ephemeral_5m_input_tokens stop_reason name input command description file_path notebook_path offset limit text thinking tool_use_id is_error
durationMs toolUseResult forkedFrom sessions""".split()) | set(telemetry.USAGE_KEYS)
# Where the collector reads its figures. Anywhere else (tool input, result of a tool, unknown key) the same names may hold anything.
STRUCTURE = {"line": {"message"}, "message": {"content", "usage"}, "usage": {"cache_creation"}, "content": {"content"}}  # place: places in it
NUMBERS = {
    "usage": set(telemetry.USAGE_KEYS),
    "cache_creation": {"ephemeral_1h_input_tokens", "ephemeral_5m_input_tokens"},
    "line": {"durationMs"},
    "Read": {"offset", "limit"},
}
_BLOCKS = {"assistant", "user", "system", "message", "text", "thinking", "tool_use", "tool_result", "image", "derived-from"}
VALUES = {
    ("line", "type"): _BLOCKS.__contains__,
    ("line", "subtype"): {"turn_duration", "compact_boundary"}.__contains__,
    ("line", "effort"): {"low", "medium", "high", "xhigh", "max"}.__contains__,
    ("line", "version"): re.compile(r"\d+(\.\d+){1,3}").fullmatch,
    ("message", "type"): _BLOCKS.__contains__,
    ("message", "role"): {"assistant", "user"}.__contains__,
    ("message", "stop_reason"): {"end_turn", "tool_use", "max_tokens", "stop_sequence"}.__contains__,
    ("message", "model"): re.compile(r"claude-(opus|sonnet|haiku|fable)-\d{1,2}(-\d{1,2})?(-20\d{6})?|<synthetic>").fullmatch,
    ("content", "type"): _BLOCKS.__contains__,
    ("content", "name"): telemetry._KNOWN_TOOLS.__contains__,
}


class _Sanitizer:
    def __init__(self):
        self.salt, self.first = secrets.token_bytes(32), None

    def hash(self, text, shortest=0):
        """Same length, and still accepted as an id by the collector."""
        size = max(len(text), shortest)
        return telemetry._hash(self.salt, text)[:size].ljust(size, "x")

    def time(self, text):
        """The date is dropped, the gaps are kept."""
        try:
            at = datetime.datetime.fromisoformat(text).astimezone(datetime.timezone.utc)
            self.first = self.first or at
            return (EPOCH + (at - self.first)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        except (ValueError, OverflowError, OSError):  # OSError: a date before 1970 without a time zone, on Windows
            return self.hash(text)

    def string(self, place, key, text):
        if (place, key) == ("line", "timestamp"):
            return self.time(text)
        if place in telemetry.SHELLS and key == "command":
            family = commands.family(text)
            if family != "other" and len(text) >= len(family):
                return f"{family} {self.hash(text)}"[:len(text)]
        known = VALUES.get((place, key))
        return text if known and known(text) else self.hash(text)

    def value(self, value, place, key=None):
        """`place`: a key of STRUCTURE, `cache_creation`, the known tool whose input this is, or None for data of any kind."""
        if isinstance(value, dict):
            tool = value.get("name") if place == "content" and value.get("name") in tuple(telemetry._KNOWN_TOOLS) else None
            safe = {}
            for k, v in value.items():
                inner = tool if k == "input" else k if k in STRUCTURE.get(place, ()) else None
                # A key of any kind keeps at least 12 characters, for two short ones not to become the same
                safe[k if k in KEYS else self.hash(k, 12)] = self.value(v, inner if isinstance(v, (dict, list)) else place, k)
            return safe
        if isinstance(value, list):
            return [self.value(v, place) for v in value]
        if isinstance(value, str):
            return self.string(place, key, value)
        if value is None or isinstance(value, bool):
            return value
        return telemetry._count(value) or 0 if key in NUMBERS.get(place, ()) else 0


def sanitize(lines):
    """([safe line], number of lines dropped: not JSON, or nested too deep)."""
    worker, safe, dropped = _Sanitizer(), [], 0
    for raw in lines:
        try:
            safe.append(json.dumps(worker.value(json.loads(raw), "line")).encode("ascii") + b"\n")
        except (ValueError, RecursionError):
            dropped += 1
    return safe, dropped


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("source", type=pathlib.Path)
    parser.add_argument("out", type=pathlib.Path, help="file to create, never replaced")
    args = parser.parse_args(argv)
    try:
        with args.source.open("rb") as fh:
            safe, dropped = sanitize(fh)
        with args.out.open("xb") as fh:
            fh.writelines(safe)
    except OSError as exc:
        parser.error(str(exc))
    print(json.dumps({"lines": len(safe), "dropped": dropped}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
