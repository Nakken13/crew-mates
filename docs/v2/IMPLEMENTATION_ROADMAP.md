# V2 — Roadmap, execution guide, coverage

The task files in `crew/TODO/` and the batches in `crew/CLAUDE_BATCH.md` are the authority; this page explains the order.
They are **local** (ignored by Git in this repository): do not delete the checkout. This page and the other `docs/v2/` files must be
committed on `main` before the first batch worktree is created, otherwise the tasks cannot read them.

## 1. Tasks

Size: S=1, M=2, L=4 relative units (64 in total). They are not hours.

| ID | Task | Batch | Priority | Risk | Size | Waits for |
|---|---|---|---|---|---|---|
| 01 | `v2-crewlib-package` | foundation | P0 | R4 | M | — |
| 02 | `v2-local-store` | foundation | P0 | R4 | M | 01 |
| 03 | `v2-config-doctor` | foundation | P1 | R2 | S | 02 |
| 04 | `v2-fix-batch-metrics` | mods | P0 | R2 | S | — |
| 05 | `v2-fix-cache-ttl-source` | mods | P1 | R1 | S | 04 |
| 06 | `v2-output-digest-mod` (conditional) | mods | P2 | R3 | L | 03, 05, 08, 10 |
| 07 | `v2-efficiency-command` | mods | P2 | R2 | S | 05, 12 |
| 08 | `v2-spike-live-capabilities` | spike | P0 | R0 | S | — |
| 09 | `v2-transcript-collector` | telemetry | P0 | R3 | L | 02 |
| 10 | `v2-baseline-snapshot` | telemetry | P0 | R1 | S | 09 |
| 11 | `v2-bench-harness` | telemetry | P1 | R2 | M | 09 |
| 12 | `v2-efficiency-report` | telemetry | P1 | R2 | M | 10, 14 |
| 13 | `v2-loop-report` | telemetry | P3 | R1 | S | 10 |
| 14 | `v2-task-events` | engine | P0 | R4 | M | 02 |
| 15 | `v2-risk-floor` | engine | P1 | R4 | M | 03, 14 |
| 16 | `v2-quality-evidence` | engine | P1 | R4 | M | 15 |
| 17 | `v2-checkpoint-hooks` | engine | P1 | R4 | M | 08, 16, 23 |
| 18 | `v2-route-advice` | engine | P2 | R4 | M | 16 |
| 19 | `v2-blob-index` | context | P1 | R2 | L | 02 |
| 20 | `v2-context-manifest` | context | P1 | R2 | M | 19 |
| 21 | `v2-context-recall-gate` | context | P1 | R1 | M | 20 |
| 22 | `v2-knowledge-store` | knowledge | P1 | R3 | L | 02 |
| 23 | `v2-checkpoint-module` | knowledge | P1 | R2 | M | 02 |
| 24 | `v2-persona-contracts` | prompts | P1 | R2 | S | — |
| 25 | `v2-targeted-rereview` | prompts | P0 | R2 | S | 24 |
| 26 | `v2-close-skill` | prompts | P2 | R2 | M | 18, 22, 25 |
| 27 | `v2-start-context` | prompts | P2 | R2 | M | 17, 21, 22, 26 |
| 28 | `v2-batch-planner` | planner | P2 | R2 | M | 01 |
| 29 | `v2-heavy-run-lock` | planner | P2 | R4 | M | 02 |
| 30 | `v2-release-quick-wins` | release | P1 | R3 | S | 04, 05, 24, 25 |
| 31 | `v2-e2e-compat` | release | P1 | R3 | L | 03, 06, 07, 11, 13, 27, 28, 29 |
| 32 | `v2-docs-onboarding` | release | P2 | R0 | S | 30, 31 |
| 33 | `v2-release-final` | release | P2 | R3 | S | 31, 32 |

Parked in `crew/ICEBOX/`, each with a numeric trigger: `v2-live-loop-warnings` (I1), `v2-learning-advisor` (I2).

**Critical path (22 units):** 01 → 02 → 14 → 15 → 16 → 18 → 26 → 27 → 31 → 32 → 33. The `engine` batch decides the end date: keep one session on it.

**Can start now:** 01, 04, 08, 24.
**Wait for a measurement or an answer:** 06 (spike + baseline), 17 (spike, for one action), 27 (recall gate, for the file list), I1 and I2.

## 2. Waves

| Wave | Content | Leaves when |
|---|---|---|
| 1. Quick wins | 04, 05, 08, 24, 25, then release 30 | metrics corrected, second reviews limited, spike answered |
| 2. Foundation and measurement | 01, 02, 03, 14, 09, 10, 11 | baseline written; decisions on 06 and I1 have their figures |
| 3. Capabilities | 15, 16, 18, 17, 19-23, 12, 13, 28, 29 | recall gate decided; risk and evidence active |
| 4. Integration | 26, 27, 07, 06 if "go", 31, 32, release 33 | end-to-end tests green, results published |

This differs from the order suggested in the brief: quick wins come first because they need no foundation, and quality and risk come
before context and knowledge because they are on the critical path. Phase 11 (learning) is parked for lack of data.

## 3. Batches

Zones are in `crew/CLAUDE_BATCH.md`. No two V2 batches overlap (checked). One session per batch.

| Batch | Goal | Shared context | Entry | Exit | Integration check | Rollback | Relative cost |
|---|---|---|---|---|---|---|---|
| foundation | place for new code, store, settings | `crew_update.py`, packaging scripts | docs committed | 01-03 closed, CI green | upgrade test on a fixture project | revert: nothing uses it yet | medium |
| mods | reliable figures on screen, `/crew-efficiency`, digest | `register.ts`, `shared.ts` | none | 04, 05, 07 closed; 06 done or no-go | mod tests, plugin loads | revert the mod; `output_digest : off` | medium |
| spike | verified facts | capability matrix | user's agreement for a live session | 6 answers | changes in `docs/v2/` only | not needed | low |
| telemetry | reference figures, benchmark, report | transcript format | 02 merged | 09-13 closed | totals equal the fixtures | `telemetry : off`, `store purge` | high |
| engine | events, risk, evidence, route, checkpoint hooks | `crew_hook.py` and its tests | 02 merged | 14-18 closed | complete hook test suite, with and without `crewlib` | one revert per task; keys are additions | high |
| context | file suggestions | index | 02 merged | recall decision written | recall script | `context_manifest : off` | high |
| knowledge | findings and checkpoints | store, Git state | 02 merged | 22, 23 closed | staleness tests | entries stay readable Markdown | medium |
| prompts | cheaper reviews, shorter skills | skills, reviewer | none | 24-27 closed | mirrors, dry runs on fixtures | revert the skill | medium |
| planner | better grouping, one heavy run at a time | batch functions | 01 merged | 28, 29 closed | random schedules without conflict | commands are optional | medium |
| release | delivery | whole program | see 30 | 33 closed | end-to-end tests | previous version | medium |

Sharing between batches: `docs/v2/changelog.d/` is outside every zone on purpose (one file per task).
`v2-crewlib-package` must be merged before any batch that adds a module, otherwise mirrors are not generated.

## 4. Sessions

Schedules computed from sizes, dependencies and zones; "use" = share of time a session has work.

| Sessions | Length | Use | Assignment |
|---|---|---|---|
| 1 | 64 | 100% | waves in order |
| 2 | 35 | 91% | A: foundation → engine → context · B: mods, prompts, spike → knowledge → telemetry |
| 3 | 26 | 82% | A: foundation → engine · B: quick wins → telemetry → mods · C: knowledge, context → prompts |
| 4 | 22 | 73% | as 3, plus D: spike → telemetry → planner |

**Recommended: 2 sessions, 3 at most.** The fourth gains 4 units and stays idle a quarter of the time; on a 16 GB machine it also adds heavy test runs
before `v2-heavy-run-lock` exists. The assignment is indicative: `/crew-start` picks the first startable batch, in file order.

## 5. Execution guide

| Work | Model | Effort | Review |
|---|---|---|---|
| Engine, store, locks, risk, evidence (R4) | session model, Opus class | high | deep |
| Algorithms and data (09, 19, 20, 22, 28) | session model | high | deep (engine floor) |
| Bounded modules (03, 11, 12, 13, 21, 23) | Sonnet class | medium to high | deep (engine floor) |
| Mods 04, 05, 07 | Sonnet class | medium to high | deep (engine floor) |
| Prompts and personas (24-26) | session model, except 24 | high | standard |
| Docs, spike | Sonnet class | medium | quick |

- **Review cost of this program:** 26 of 33 tasks get a deep review, 18 of them only because a file sits under `hooks/` or `scripts/`, generated mirrors included (audit A14, question Q6). Do 25 early: it lowers the cost of all the others.
- **One task, one session.** Start a new session after each closure; the average context here is already ~108k tokens.
- **Tests:** during work, the test file of the module. At closure, `python -m pytest crew scripts -q`. The full mod and end-to-end suites at the end of each wave and before each release. R4 tasks: concurrency tests on Windows *and* Linux before merging.
- **Never at the same time:** two complete test suites on a 16 GB machine.
- **A no-go is a success:** write the figures, close the task, tick its remaining actions as "not applicable: no-go".

## 6. Coverage of the brief

| Requested | Answer |
|---|---|
| **A** Token classes, tool calls and sizes, agents, durations, compactions, context growth | 09 |
| **A** Per task: retries, reopening, first-pass, regressions, validation coverage | 14, 16, 12 |
| **A** Repeated reads and investigations, cross-session duplication | 09, 13, 12 |
| **A** Baseline, benchmark, cold and warm cache, trace replay, overhead | 10, 11, 31 |
| **B** Incremental index, symbols, imports, tests, Git history, branches, worktrees, dirty files | 19 |
| **B** Ranking, manifest, budget, confidence, manual override, fallback | 20 |
| **B** Proof of relevance | 21 |
| **B** API producers/consumers, semantic relations | Partly: imports and co-change (19). Cross-language API links rejected: not reliable without language-specific analysis |
| **B** Tree-sitter, embeddings | Rejected (D5) |
| **C** Entries, metadata, staleness, conflicts, precedence, concurrency, archive, deletion | 22 |
| **C** Selective retrieval at start, contribution at closure | 27, 26 |
| **D** Task discovery, counts, dependencies, batch status, diff statistics | Exists: `next-task`, `count`, `status`, `lint`, `close` |
| **D** Output reduction: tests, build, lint, types | 06, conditional |
| **D** Checklist validation, evidence collection | 16 |
| **D** Coverage summaries, choice of relevant tests | Partly: test links (19) shown in the file list (20). No automatic choice: a wrong one would hide a regression |
| **E** Advice, overrides, escalation, fallback, no model call to route | 18; persona effort 24 |
| **E** Switching the session's model | Rejected (D7) |
| **E** Historical success rates | I2, parked |
| **F** Profiles, statuses, evidence, implemented versus verified | 16, 26 |
| **G** R0-R4, content signals, project risk zones | 15 |
| **G** Independent first opinion, targeted re-review, findings with evidence | 25 |
| **H** Detection rules | 13 |
| **H** Failure memory | 22 (`failed-approach`), 23 |
| **H** Warnings during work | I1, parked |
| **I** Affinity, critical path, sessions, memory | 28 |
| **I** Cycle detection, zone locks, stale locks, worktrees | Exists: `lint`, `LocksMutex`, `purge_stale_locks`, `start` |
| **I** Shared heavy tests, reuse of evidence | 29 |
| **I** Symbol-level overlap | Rejected: finer locks would weaken a protection that works |
| **J** Checkpoint, freshness, branch mismatch, recovery | 23 |
| **J** Hooks, continue/compact/restart advice | 17, 27 |
| **K** Report, advice, command | 12, 07 |
| **L** Statistical learning | I2, parked |
| **M** Agent audit, report contracts, activation criteria | 24 |
| **M** Skill loading, reference files, handoff information | 26, 27 |
| **N** Storage, schema, corruption, retention, purge | 02 |
| **N** Privacy | common rule 7; tests in 02, 09, 19, 22, 23 |
| **N** Upgrade, uninstall, old versions | 01, 31, 33 |
| **O** Settings, diagnostics, documentation | 03, 32 |
| **O** Named profiles | Rejected (D13) |
| Defects found by the audit (metrics, cache timer), early release | 04, 05, 30 |
| Capability verification | `CAPABILITY_MATRIX.md`, 08 |
| Optimization targets and counter-metrics | `BASELINE_AND_BENCHMARK_PLAN.md` § 4 |
