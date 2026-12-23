# -*- coding: utf-8 -*-
"""Synthetic Claude Code transcripts built from `fixtures/<category>.json`. No real conversation is in them.

A fixture is a list of steps and the totals known for them:
- a request: `prefix` (tokens already seen), `new` (tokens added), `output`, `tools` as [name, input, output characters
  or None for an image, error], and optionally `session`, `agent` + `agent_type`, `lines` (usage lines of one streamed answer);
- `{"turn_ms": n}` ends a turn, `{"compaction": true}` is a compaction.
Each one is written in two forms. Warm: requests follow each other, `prefix` is read from the cache. Cold: every request
comes after a gap longer than the cache lifetime, so everything is written again (the worst case).
"""
import json
import pathlib
import re
import time

FOLDER = pathlib.Path(__file__).resolve().parent / "fixtures"
START = 1_796_000_000  # 2026-11-30
GAP = {"warm": 60, "cold": 2 * 3600}
INPUT = 2  # uncached tokens of each request


def load(folder=FOLDER):
    """[(category, form, content)] in a fixed order."""
    specs = [(path.stem, json.loads(path.read_text(encoding="utf-8"))) for path in sorted(folder.glob("*.json"))]
    return [(name, form, spec) for name, spec in specs for form in GAP]


def expected(spec, form):
    """Known totals of one form."""
    common = {key: value for key, value in spec["expected"].items() if key not in GAP}
    return {**common, **spec["expected"][form]}


def write(spec, form, root, config, prefix):
    """Write the transcripts of a project located at `root` under the Claude Code folder `config`; their paths.
    `prefix` starts every id: two traces with the same one would share their messages."""
    folder = config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root))
    files, agents, now = {}, {}, START
    for n, step in enumerate(spec["steps"]):
        session, agent = f"{prefix}-{step.get('session', 'a')}", step.get("agent")
        agent_id = f"{prefix}-{agent}" if agent else None
        path = f"{session}/subagents/agent-{agent_id}.jsonl" if agent else f"{session}.jsonl"
        lines = files.setdefault(path, [])
        if agent:
            agents[path] = step["agent_type"]

        def add(kind, at, **more):
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + ".000Z"
            lines.append({"type": kind, "timestamp": stamp, "sessionId": session, "cwd": str(root), "version": "2.1.356", **more})

        if "turn_ms" in step:
            add("system", now + 30, subtype="turn_duration", durationMs=step["turn_ms"])
            continue
        if "compaction" in step:
            add("system", now + 31, subtype="compact_boundary")
            continue
        now += GAP[form]
        read, written = (step["prefix"], step["new"]) if form == "warm" else (0, step["prefix"] + step["new"])
        tools = [(f"toolu-{prefix}-{n}-{i}", *tool) for i, tool in enumerate(step.get("tools", []))]
        calls = [{"type": "tool_use", "id": tool_id, "name": name, "input": data} for tool_id, name, data, *_ in tools]
        count = step.get("lines", 1)
        for i in range(count):  # the output grows from one line to the next, the calls come last
            usage = {"input_tokens": INPUT, "output_tokens": step["output"] * (i + 1) // count, "cache_read_input_tokens": read,
                     "cache_creation_input_tokens": written,
                     "cache_creation": {"ephemeral_1h_input_tokens": 0 if agent else written, "ephemeral_5m_input_tokens": written if agent else 0}}
            add("assistant", now + i, effort="high", message={
                "id": f"msg-{prefix}-{n}", "role": "assistant", "model": "claude-opus-5-6", "content": calls if i == count - 1 else [], "usage": usage})
        for tool_id, _, _, chars, error in tools:
            content = [{"type": "image", "source": {}}] if chars is None else ("synthetic output\n" * (chars // 17 + 1))[:chars]
            add("user", now + 10, message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": content, "is_error": error}]})
    for name, lines in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8", newline="\n")
        if name in agents:
            path.with_suffix(".meta.json").write_text(json.dumps({"agentType": agents[name]}), encoding="utf-8")
    return [folder / name for name in files]
