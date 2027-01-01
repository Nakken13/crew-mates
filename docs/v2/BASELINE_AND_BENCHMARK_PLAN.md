# V2 — Baseline and benchmark plan

No live model call anywhere in this plan. A live benchmark would need its own go-ahead and spending cap.

## 1. Definitions

| Metric | Definition | Kind |
|---|---|---|
| Input, output, cache read, cache write | sum of `usage` per **unique message id** | measured (transcript format guard) |
| Context per request | input + cache read + cache write of one request | measured |
| Tool output size | characters of `tool_result` blocks, by tool and command family | measured |
| Repeated read | same file, overlapping range, unchanged blob, same session | measured |
| Repeated command | same normalized command, no write in between, same session | heuristic |
| Cross-session duplication | same blob read by ≥ 2 sessions within 24 h | heuristic |
| Agent overhead | tokens of subagent transcripts, by agent type | measured |
| Review overhead | agent overhead of the reviewer type, and runs per closure | measured |
| Active duration | sum of turn durations; never wall clock | measured |
| Tokens per task | usage inside the task's event intervals (D4) | measured when attributed, else unavailable |
| Validated task | closed, no evidence line `FAIL`/`BLOCKED`/`NOT RUN`, not reopened within 14 days | heuristic |
| First-pass acceptance | closed after one review without a Critical or Important finding | measured once evidence exists |
| Reopening | task back in `CURRENT_TASKS/` after its `HISTORY` entry | measured |
| Regression | a later task that names this one in a `Regression of:` line | measured if declared |
| Compactions | compaction boundaries in the transcript | measured |
| Quota consumption | — | **unavailable**: only the 5h/7d percentages can be shown |

Tokens are shown per class (input, output, cache read, cache write). There is no single "total" weighted by API prices.

## 2. Reference values (this repository, 2026-11-30 → 2026-12-22)

See `CURRENT_STATE_AUDIT.md` § 1. Provisional: produced by a throwaway script. `v2-baseline-snapshot` replaces them with a
reproducible `docs/v2/baseline/<repo>.json` that is never overwritten; a later snapshot is a new file.

## 3. Offline benchmark

`python scripts/dev/bench/run.py [--compare <baseline.json>]`

- **Fixtures:** synthetic transcripts and repositories written by hand. No copy of a real conversation. A recorded trace may be added only after a sanitizer keeps structure, sizes and hashes and drops all text.
- **Categories:** docs update, simple fix, frontend component, multi-file refactor, backend feature, algorithm change, database migration, cross-stack feature, design-heavy screen, multi-session work, investigation.
- **Cache scenarios:** each trace exists in warm (reads dominate) and cold (a gap longer than the TTL, writes dominate) form.
- **What is scored:** collector totals against known totals; risk level against the expected level; digest size *and* preserved failures; loop detector hits and false positives; planner output; store and index timing.
- **Exit code:** 1 when a quality score drops, or a size or time score worsens by more than 10% against the baseline.
- **Real-history check:** `scripts/dev/eval_context_recall.py` replays past commits and measures how many changed files the manifest would have listed.

What it cannot show: whether a model really works better. Only the before/after comparison of real tasks can, with the caveats below.

## 4. Targets and fair evaluation

The figures come from the brief. They are aspirations, not commitments and not acceptance criteria.

| Target | How to evaluate | Counter-metric (harmful if it worsens) |
|---|---|---|
| Tokens per validated task −30 to −50% | median per category × risk, ≥ 8 tasks on each side, same model family | reopenings, Important findings, clarification turns |
| Repeated investigations −50 to −70% | repeated reads and cross-session duplication; **starting level is near zero here**, likely not reachable on this repository | files missed (found late in the task) |
| Unneeded tool output −50 to −80% | digested commands only, before/after characters | reruns of the same command, opening of the full log |
| Reopenings −40% | reopenings per closed task; needs months of data | longer closures |
| Fewer specialist calls | reviewer runs per closure (today ~2.3, 44 runs for ~19 closures) | defects found after closure |
| First-pass rate | first-pass acceptance | review severity inflated or deflated |
| Zero mandatory cost | no new dependency, account or service | — |

Rules: compare like with like (category, risk, model); show the sample size; below 8 tasks print "not enough data"; use medians;
a model used on hard tasks is not "less efficient"; report the overhead of the tooling itself.

## 5. Acceptance of the measurement system itself

- Totals equal the known totals of every fixture, duplicated usage lines included.
- A second import of the same transcripts adds zero rows.
- A transcript with an unknown shape gives "unavailable", not a wrong number.
- Importing 100 MB takes less than 9.3 times the CPU time of decoding the same file (`json.loads` on each line, median of 3); an incremental import with
  no new data takes less than 1 s of CPU. Measured on 2027-01-01: 3.1 to 4.4 times, that is 0.9 to 2.9 s of CPU on the CI runners and 2.1 to
  4.4 s on the laptop. Not a limit in elapsed seconds: the same code took from 1 to 14 s on the CI, depending on the load of the runner.
- A test searches the database for text planted in the fixtures and finds none.
