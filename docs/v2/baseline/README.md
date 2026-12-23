# V2 baseline

`crew-mates.json` is the reference that later snapshots of this repository are compared with. It covers 2026-11-30 → 2026-12-22,
that is, everything before the first V2 change (merged on 2026-12-23 at 00:35). Never edit or replace it: a later snapshot is a new file.

```bash
python crew/crew_tools.py telemetry snapshot --out docs/v2/baseline/<name>.json --until 2026-12-23
```

`--since` and `--until` (excluded) are days in local time. The command imports new transcripts first and refuses to write over a file.
With the same transcripts, task history, plugin version and absolute dates, two runs give the same file except for `created_at`.

Only this repository is measured: the owner chose not to include a consumer project (question Q2, 2026-12-23).
**Nothing here can be generalized to other projects.**

`crew-mates-2026-12-23.json` is the second snapshot (`--since 2026-12-23`): the day V2 was built. How to read it: `../e2e-results.md`, § 3.

## Figures

35 main sessions, 939 main requests, 57 subagent runs, 1283 tool calls.

| Measure | Value |
|---|---|
| Main tokens: cache read / cache write / uncached / output | 100.3M / 2.94M / 2.2k / 634k |
| Subagent tokens: cache read / cache write / uncached / output | 7.68M / 1.79M / 0.6k / 232k |
| Average context per main request | 109.9k tokens |
| First-request context (median) | 58.6k tokens |
| Compactions | 0 |
| Tool output, main sessions / everything | 1.61M / 3.35M characters |
| Largest tenth of shell calls (main) | 52% of shell output |

In the JSON, each figure has its sample size `n` and a `kind`: `measured`, `heuristic` (a rule that can be wrong) or `unavailable`.

## Decision inputs

| Decision | Input | Sample | Reading |
|---|---|---|---|
| Output digest (gate: ≥ 10% of tool output on one project) | test/build/lint calls: **3.2%** of tool output in main sessions, 1.9% with subagents | 931 / 1283 calls | Probably below the gate here, not proven: the ceiling is 21.2% (12.1% with subagents), if every call holding a command whose purpose is not known (`python x.py`, `node`, a private script…) were a check. A one-off pattern search in those calls, main sessions, found 29 that look like checks, 23.4k characters: about 4.6% in total. |
| Loop warnings (parked; trigger in the I1 task: 2 projects, 50 sessions, > 3% of tokens) | exact repeats: **2** commands, 0 reads; overlapping reads: 1 in main sessions, 2 with subagents | 698 main shell calls (923 with subagents), 43 reads (71) | Almost no repetition. The trigger is not met: one project, 35 sessions. |
| Checkpoint | requests above 150k: **16.5%** of main requests, **28.8%** of main input tokens, in 10 of 35 sessions | 939 requests | Long contexts are a large share of the input. |
| Reviewer runs per closure | **2.9** (44 runs, 15 closures); 67% of subagent cache writes | 15 closures | Reviews are the largest subagent cost. |

These are inputs, not the decisions: each one is taken in its own task.

## Compared with the audit (`CURRENT_STATE_AUDIT.md` § 1)

The audit left its own planning session out. A snapshot that stops at 2026-12-22 (`--until 2026-12-22`) leaves out that whole day, and
gives the audit's figures: 94.9M cache read, 2.50M cache write, 532k output, 107.8k per request, 9 sessions above 150k, 26% of input
above 150k, 635 Bash calls for 960k characters, 56 subagent runs including 44 reviewers. Gaps above 5%:

| Figure | Audit | Here | Why |
|---|---|---|---|
| Sessions | 30 | 35 | 3 sessions of 2026-12-22 are included. The other 2 are not identified; they hold 2 requests in all (903 against 901). |
| Output, cache write, cache read | 532k, 2.48M, 94.8M | 634k, 2.94M, 100.3M | the 3 sessions of 2026-12-22 (36 requests) |
| Input above 150k | 26% | 28.8% | same |
| Bash output, main | 960k | 1.46M | same: they read many files |
| Agent output, main | 57k | 67k | same |
| Largest tenth of shell calls | 45% | 52% | same |
| Shell calls above 10k characters | 6 | 23 | same |
| Sessions above 150k | 9 | 10 | one session of 2026-12-22 |
| Subagent cache writes | 1.66M | 1.79M | one more run on that day; the reviewer share goes from 72% to 67% |
| pytest output | 61k | 51k (all checks) | the audit counted every command containing the word `pytest`, searches for it included (that rule gives 61,297 again) |
| Read-like, git and other commands | 577k, 309k, 13k | 940k, 112k, 354k | besides that day, another rule: a call is filed under the check it runs, else under a program whose purpose is not known, else under its first command |
| Closures | ~19 | 15 | the audit counted calls of the close skill; here, dated entries of the task history since the first subagent transcript |
| Exact repeated reads | 1 of 43 | 0 of 43 | here the content read must also be the same; the overlapping read is counted apart |

## Limits

- The first subagent transcript available is from 2026-12-08, the first main one from 2026-11-30: subagent totals are a floor.
- 11 of the 35 sessions have only one or two requests, most of them on Haiku. They lower the figures given per session.
- The whole output of a compound command counts as check output when one of its parts is a check. A script that runs tests under
  another name is only covered by the ceiling, which counts every call holding such a script.
- An edit made by a shell command is not seen when repeats are counted.
- Sizes are those kept in the transcript, in characters, not tokens.
- The Claude Code versions are those that started the transcripts, noted when they were imported.
- A check inside a command substitution given as an argument (`echo $(pytest)`) or after a single `&` is not seen, not even by the ceiling.
  None was found in the calls measured here.
