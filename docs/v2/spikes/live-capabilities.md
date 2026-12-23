# Spike: live check of the interfaces V2 relies on

Run on 2026-12-23 with Claude Code **2.1.356** on Windows 11, headless (`claude -p`, stream-json input), Sonnet at medium
effort. One session of 7 turns (one of them `/compact`), one subagent, in a fixture project. Loaded with `--plugin-dir`:
a throwaway probe (mod + hooks) and this plugin. Evidence: shapes logged by the probe, compared with the session transcript.
Not covered: the interactive terminal, other operating systems, automatic compaction.

| # | Question | Answer |
|---|---|---|
| 1 | Mod `tool.call` replaces a Bash result | **yes** for a successful command; **the form tried for a failed command was rejected** |
| 2 | `PostToolUse` `updatedToolOutput` for Bash | **yes** for a successful command; the event does not fire for a failed one |
| 3 | PreCompact stdout reaches the compaction instructions | **yes** (manual compaction) |
| 4 | `turn.start` / `turn.complete` carry `agentId`; usage is the subagent's only | **yes** |
| 5 | Plugin agent `effort` appears in its requests | **yes** |
| 6 | SessionStart `compact` injects the crew digest | **yes** |

## 1. Mod `tool.call` on Bash

`await next(e)` resolves to:

- success: `{ ref, result: { stdout, stderr, interrupted, isImage, noOutputExpected, … }, text, isReadOnly? }`, no `isError`;
- failure (`exit 3`): `{ ref, result: string, text: string, isError: true }`. `result` is not an object.

Output: `result.stdout` / `result.stderr`, or `text` on failure. Error flag: `isError`. Exit status: no numeric field was
seen; on failure `text` starts with `Exit code 3`, followed by stdout then stderr.

- Success, returning `{ result: { ...ran.result, stdout: <new> } }`: the model and the transcript both got the new text.
- Failure, returning `{ isError: true, result: <string>, text: <string> }`: refused with `tool.call step resolved Bash with
  a result that does not match its output shape`. The model received that message **instead of** the command's output.
- Failure, returning the object from `next(e)` untouched: the original output and the error flag are kept.

Not tried on a failure: returning an object result (it may lose the error flag) and returning `{ deny: <text> }`.

**Consequence.** `v2-output-digest-mod` (V2-06): the interface half of its gate holds for successful commands. A failed
command must be returned untouched unless another form is proven live first. The baseline half of the gate is still open.
The transcript keeps the replaced text, not the original, so `v2-transcript-collector` (V2-09) measures sizes after replacement.

## 2. `PostToolUse` `updatedToolOutput`

Input `tool_response`: `{ stdout, stderr, interrupted, isImage, noOutputExpected }`. Returning that object with `stdout`
changed, under `hookSpecificOutput.updatedToolOutput`, replaced what the model read.
A failed command fires `PostToolUseFailure` instead, with `error: string`, `is_interrupt` and no `tool_response`.
The hook runs inside the mod's `next(e)`: it saw the original output, before the mod's replacement.

**Consequence.** Not needed as a fallback for question 1, and it would not cover failed commands either.

## 3. PreCompact

Input: `session_id, transcript_path, cwd, prompt_id, hook_event_name, trigger, custom_instructions` (`trigger: "manual"`,
`custom_instructions: null` here). The hook printed, as plain text with exit 0, a request to end the summary with a marker;
the stored summary contained it. The mod event `session.compact` had no `instructions` at that point, so a mod does not
see the hook's text there.

**Consequence.** `v2-checkpoint-hooks` (V2-17) can add its instruction through plain stdout.

## 4. Turn events for a subagent

`turn.start`: `{ text, turnId, agentId }`; `turn.complete`: `{ answer, durationMs, isAborted, turnId, agentId, reason, usage }`.
`agentId` is absent on the main loop. `usage`: `{ input_tokens, output_tokens, cache_read_input_tokens,
cache_creation_input_tokens, ephemeral_5m_input_tokens, ephemeral_1h_input_tokens, model }`.

| Turn | output | cache read | cache creation | Transcript, summed over its 2 requests |
|---|---|---|---|---|
| subagent | 56 | 3520 | 3583 (all 5m) | identical |
| parent, same period | 145 | 58168 | 459 (all 1h) | identical, subagent not included |

`/compact` raised neither event, and the transcript has no usage line for the compaction request.

**Consequence.** Session totals must add the subagents' turns to the main turns. The cost of a compaction is missing from
both sources: V2-09 must report it as unknown, not as zero.

## 5. Plugin agent effort

The agent declares `effort: low`, the session ran at `medium`. Transcript field `effort`: `low` on both subagent requests,
`medium` on every main request.

**Consequence.** `effort` in the persona files is effective.

## 6. Digest after a compaction

SessionStart fired with `source: "compact"`. The transcript has a `hook_additional_context` entry with the crew digest
after the compaction boundary, and the model quoted its `[in progress]` line. The summary also carried a copy of it.

**Consequence.** None: the current behaviour is confirmed.
