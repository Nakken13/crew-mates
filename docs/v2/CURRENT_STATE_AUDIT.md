# V2 — Current state audit

Date: 2026-12-22. Repository at `482c7a4` (plugin 1.9.0), Claude Code 2.1.356, Windows 11, Python 3.11.9.
Tags: **[F]** observed fact (code read or measured), **[H]** hypothesis, **[R]** recommendation.
Earlier audits still valid and not repeated here: `docs/audits/2026-10-01-audit-ecc-vs-crew-mates.md`,
`docs/audits/2026-12-08-audit-deterministic-pipelines.md` (most of its tiers 1-2 shipped in 1.8.x).

## 1. What a session of this repository really consumes

Source: local transcripts of this project (`~/.claude/projects/<project>/*.jsonl` and `*/subagents/*.jsonl`),
2026-11-30 → 2026-12-22, aggregates only, planning session excluded, requests deduplicated by message id.
One repository, one user: **do not generalize** before the baseline task has run on a consumer project.
Old subagent transcripts may already have been purged (the earliest one found is 2026-12-08), so subagent totals are a floor.

| Measure | Value |
|---|---|
| Main sessions / model requests | 30 / 901 |
| Main input: cache read / cache write / uncached | 94.8M / 2.48M / 2.1k tokens |
| Main output | 532k tokens |
| Average context per main request | ~108k tokens |
| First-request context (median) | ~59k tokens (system prompt, tools, all plugins of this user; crew-mates' own share not isolated) |
| Sessions that went above 150k | 9 of 30; 26% of main input tokens were spent in requests above 150k |
| Compactions | 0 |
| Tool output, main sessions | Bash 960k chars, Read 62k, Agent 57k |
| Bash output by command family | read-like (`cat`/`sed`/`grep`/`head`) 577k, git 309k, pytest 61k, other 13k |
| Bash concentration | the largest 10% of calls hold 45% of the volume; only 6 calls exceed 10k chars |
| Exact duplicate Bash commands within a session | 2 of 635 |
| Exact duplicate reads (same file and range; includes the planning session) | 1 of 43 |
| Subagent runs | 56, of which **reviewer 44** |
| Subagent cache writes | 1.66M tokens, of which reviewer 1.20M (**72%**) |

**What this changes in the plan**

1. **[F]** Cost is driven by *requests × context size*, not by prompt text size. Levers that remove round-trips, or end a session before it drifts far above 150k, matter more than trimming a skill by 1 KB.
2. **[F]** The reviewer is the largest avoidable-looking subagent cost. 44 runs for about 19 closures (19 = calls of the close skill over the period; approximate, since the two transcript sets do not start on the same day). **[H]** a good part are second full reviews after fixes.
3. **[F]** Test output is ~6% of Bash output here. A test-log reducer alone would bring little *on this repository*. **[H]** A consumer project with noisy builds may differ; it must be measured first.
4. **[F]** Exact repetition is almost absent. **[R]** No real-time anti-loop engine now: detect offline first.

**Counting trap [F]:** a transcript repeats the same `usage` on several lines for one message (1892 usage lines for 908 messages). Any sum that is not deduplicated by message id roughly doubles.

## 2. What exists and works (keep, extend)

| Capability | Where |
|---|---|
| Deterministic task choice, start, close, lint, count, status | `crew/crew_hook.py`: `next_task`, `start_task`, `close_pre`, `close_post`, `lint_crew`, `count_batches`, `crew_status` |
| Collision prevention: locks under mutex, zone gate, worktree per batch | `LocksMutex`, `gate_pretooluse`, `_try_claim_lock`, `check_zone_overlaps`, `purge_stale_locks` |
| Dependencies and cycle detection | `BLOCKED_BY_RE`, `_split_ready`, `_dependency_cycles` |
| Diff-sized review floor, sensitive paths, zone cross-check | `_close_size`, `_SENSITIVE_PATH_RE`, `close_pre` |
| Fast path: no Python spawn when no other session is active | `hooks/hooks.json` + `.gate_armed` |
| Capped session digest (2000 chars; 330 bytes of output here) | `build_session_digest` |
| Context warning at 150k, repeated every 50k | `check_context_budget` |
| Skill reports injected at load, without a round-trip | `.claude/skills/crew-run.py` |
| 0-token commands and bands | `hooks/register.ts`, `hooks/mods/*.ts` |
| Real context size in the gauge (`$.session.usage()`) | `hooks/register.ts`, `turn.complete` handler |
| Phase → model table; reviewer with a small tool set | `LIFECYCLE.md` § Subagent model routing; `.claude/agents/reviewer.md` |
| Packaging checks and generated mirrors | `scripts/dev/verify_plugin_package.py`, `scripts/dev/sync_engine.py` |

## 3. Defects and gaps

| # | Finding | Evidence |
|---|---|---|
| A1 | **[F]** `.claude/crew-batch-metrics.json` records the same completed task up to 3 times (26 records for 17 tasks), which skews the ETA averages. **[H]** a second session merges its stale in-memory `inFlightTasks` back and closes it again | `hooks/mods/batch-eta-cost.ts`, `turn.complete` ("Merge in-memory metrics") |
| A2 | **[F]** The recorded duration is wall clock from first sight to closure (up to 901 min), idle time included; `tokensUsed` weights cache reads ×0.1, a price ratio, not a token count | same file, `turnTokens`, `durationMs` |
| A3 | **[F]** No mod reads `agentId`, although `turn.start`/`turn.complete` also fire for subagents. **[H]** subagent turns are counted as main turns and restart the cache countdown | no match for `agentId` in `hooks/` ; API contract § `TurnCompleteFields` |
| A4 | **[F]** The cache timer assumes 1h. The engine exposes the exact values: `$.session.usage().promptCache.{ttl,expiresAt,lastMissCauses}` | `prompt-cache-control.ts`; open item `crew/PROBLEMS/prompt-cache-ttl-1h-affiche-5min.md` |
| A5 | **[F]** `Risky zones:` of `TESTS_POLICY.md` is never read by the engine, so a project's own risk list does not raise the review size | no match for "risky" in `crew/crew_hook.py` |
| A6 | **[F]** The review size looks at paths and line counts only, never at the diff content | `_close_size` |
| A7 | **[F]** No checkpoint: past 150k the user is told to `/clear`, but nothing saves decisions, failed attempts or the next step | `check_context_budget`; no `PreCompact` entry in `hooks/hooks.json` |
| A8 | **[F]** The 150k warning names the legacy file `CYCLE_DE_VIE.md` although `lifecycle_doc_rel()` exists | `crew/crew_hook.py:1313` |
| A9 | **[F]** `crew_hook.py` is one 3802-line file. Every engine task shares its zone, so engine work cannot be parallelized | file size; batching invariant |
| A10 | **[F]** CI runs `mods.test.ts` only; a new mod test file would be ignored | `.github/workflows/ci.yml` |
| A11 | **[F]** No persona sets `effort`, although it is supported for plugin agents | `.claude/agents/*.md` |
| A12 | **[F]** `crew-close-task` is the longest skill used at every task (11 KB), edge cases included | `.claude/skills/crew-close-task/SKILL.md` |
| A13 | **[F]** No durable per-task token attribution, first-pass result, reopening count or structured validation evidence | no such field in the engine |
| A14 | **[F]** Any file under `hooks/` or `scripts/` gives a `deep` review, tests and generated mirrors included; mirror lines are also counted twice in the size. In this repository almost every change is therefore `deep` | `_SENSITIVE_PATH_RE`, `_is_sensitive`, `_close_size` |

Not a V2 topic, left as is: `crew/PROBLEMS/crew-ui-all-sans-argument-ferme-les-volets.md`.

## 4. Leave untouched

Lock and gate semantics, remote claims, on-disk format and French aliases, the local-only closure commit,
the `.gate_armed` fast path, the solo-by-default mode.

## 5. Hypotheses checked and rejected

- "The gauge sums the turn's requests": false, `register.ts` replaces it with `$.session.usage().context`.
- "Sessions repeat the same commands and reads": false on this repository (section 1).
- "Hooks are slow": the SessionStart hook takes 414-534 ms, of which ~265 ms is bare Python start (3 runs). Acceptable once per session; it would not be on every tool call.
