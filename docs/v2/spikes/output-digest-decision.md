# Decision: no output digest (V2-06)

**No-go**, 2026-12-23. The mod `hooks/mods/output-digest.ts` is not built. Rule: `V2_TARGET_ARCHITECTURE.md` D10, both conditions needed.

| Condition | Result |
|---|---|
| 1. A mod can replace a Bash result and still knows its exit status | Met for successful commands only (`live-capabilities.md` § 1) |
| 2. Test/build/lint outputs are ≥ 10% of tool output on a measured project | **Not met** |

## Figures

This repository only (owner's answer to Q2), transcripts up to 2026-12-22 included. Share of all tool output, in characters:

| Calls | Main sessions | With subagents |
|---|---|---|
| Known checks (pytest, tsc, ruff…) | 2.97% (96 calls) | 1.78% (102) |
| Known checks, successful and above 4000 characters | **0% (0 calls)** | **0% (0)** |
| Purpose unknown (`python x.py`, `node`…) whose output looks like a check | 1.79% (19) | 0.89% (19) |
| Purpose unknown, successful and above 4000 characters, whatever the output | 8.03% (18) | 4.35% (20) |
| Same, without a pipe or a redirection | 1.85% (2) | 0.91% (2) |

The baseline left this open because its ceiling was 21.2%. That ceiling counts outputs the digest would never touch: failed or short ones.
Without them, it is 8.0% even if every command of unknown purpose were a check, and 1.9% with the "no pipe, no redirection" rule.

## Limits

- One-off count, not a snapshot. It reads the transcripts directly and finds 1025 main calls and 1.78M characters, against 931 and 1.61M
  in the baseline; the difference was not investigated. With the baseline's total as divisor, the 8.03% becomes 8.9%, still below the gate.
- Commands are classified by the collector's own rule (`telemetry._family`), "looks like a check" by a pattern search: both can be wrong.
- Says nothing about other projects: none was measured.

## Reopen if

A project measured with the owner's agreement shows successful test/build/lint outputs above 4000 characters at ≥ 10% of its tool output.
Failed commands stay out of reach until another return form is proven in a live run.
`output_digest` remains a recognized key of `CREW_CONFIG.md`, but nothing reads it to shorten an output.
