# V2 — End-to-end results

Date: 2026-12-23. Engine 1.10.0 plus the V2 work merged since, on `main` at `0b53f8e`. Reference: version 1.9.0, commit `0d554ac`, run for real.
Tests: `scripts/dev/test_v2_e2e.py`. No model was called.

## 1. Result

| Scenario | Result |
|---|---|
| Whole flow: new task, start in a worktree, brief, checkpoint fresh then stale, pre-closure at R2 and R4, closure, merge, knowledge given to the next task, efficiency report | passes |
| Two sessions at once: four starts for two tasks, checkpoints, usage import and heavy lock together, zones guarded | passes |
| Upgrade from 1.9.0 in the plugin layout, a manual clone, and a clone with French names: `crew/`, code and `docs/` identical byte for byte (root files too), work resumed and closed, then 1.9.0 run again on the result | passes; in both clone layouts the documents at the root were overwritten (defect 2, fixed since) |
| Degraded modes, table below | start and closure as in 1.9.0; one regression found in the guard (defect 1, fixed since) |
| Uninstall: `crew/` stays plain text; `store purge --yes` removes `crew/.local/` | passes, see the limit below |

"As in 1.9.0" means: next task, start, exit codes, locks, `Edit` blocked in a zone held by another session, refusal of a second session, pre-closure, end of turn, merge, batch file, code and list of files in
`crew/` are equal, after replacing folders, commits and times. Keys added since are ignored. Not compared in each degraded mode: the text shown at
the start of a session, `PreCompact`, and shell commands read by the guard.

| Degraded mode | How it is produced | What the user is told |
|---|---|---|
| No `crewlib` | the package is not copied | risk: "size rules only" |
| Corrupt store | database overwritten with text | `doctor` lists it; the file is set aside and a new one is made |
| No FTS5 | SQLite refuses the module | `doctor`: not available; `context` still finds the file |
| No Git | empty `PATH` | `doctor`: Git not found; `start` is refused and says why (it said nothing: defect 3, fixed since) |
| Read-only `crew/.local/` | folder and files on Linux, files only on Windows | report: unavailable |
| Unknown transcript format | lines of another shape | no figure is shown |
| Settings off | `output_digest`, `context_manifest`, `telemetry` | `doctor`: `telemetry` off, the two others not in use (not kept, so their lines have no effect); nothing is read. `review_floor` has no `off` |

**Limit of the uninstall.** "Only versioned files stay" is not exactly true: `INDEX.md`, `BATCH_LOCKS.md`, `crew_lock.json` and `.task_state.json`
stay in `crew/` outside Git, as they already did with 1.9.0. V2 adds none. `heavy run` leaves `~/.crew-mates/heavy.db` in the home folder,
which no command deletes.

## 2. Defects found

All are fixed since, each with its test.

| # | Defect | In 1.9.0 | Task |
|---|---|---|---|
| 1 | Without `crewlib`, a shell command (`rm`, `mv`, `>`) may touch a zone locked by another session. `Edit` and `Write` are still blocked. | no: **regression** | `fix-guard-without-crewlib` (fixed) |
| 2 | `/crew-update` after a seeding replaces the project's `CLAUDE.md`, `AGENTS.md`, `PRODUCT.md`, `CONTRIBUTING.md`, `SECURITY.md` and `check_placeholders.py` with those of the crew-mates repository. **Loss of text** if they are not in Git. | yes | `fix-update-overwrites-project-docs` (fixed) |
| 3 | `start` without Git prints nothing, exits 0 and keeps the lock. | yes | `fix-start-without-git` (fixed) |
| 4 | A command that only quotes `crew-resume:<task>.md` locks that task, even if it does not exist. New in V2: the event log keeps it, and the efficiency report shows it. | lock only | `fix-resume-marker-ghost-task` (fixed; quoting the marker of a task in progress or paused still claims it) |

## 3. Figures

### Measured

Usage of this repository, from its transcripts. First reference: `baseline/crew-mates.json`; second: `baseline/crew-mates-2026-12-23.json`.

| Measure | 2026-11-30 → 12-22 | 2026-12-23 |
|---|---|---|
| Sample: main sessions / main requests / tool calls (subagents included) | 35 / 939 / 1283 | 34 / 1273 / 2500 |
| Average context per main request | 109.9k tokens | 165.1k tokens |
| First-request context (median) | 58.6k tokens | 60.1k tokens |
| Main requests above 150k tokens | 16.5% | 61.7% |
| Compactions | 0 | 3 |
| Closures in the task history | 18 | 32 |

Time of the `PreToolUse` guard, median of 20 runs each, versions alternated, Windows 11, Python 3.11, other programs running:

| Call | 1.9.0 | Now | Difference (10% allowed) |
|---|---|---|---|
| Hook, no other session, `Edit` | 22.5 ms | 23.5 ms | +4.3% |
| Hook, no other session, `Bash` | 45.3 ms | 43.8 ms | -3.3% |
| `crew_hook.py` alone, `Edit` | 151.1 ms | 159.0 ms | +5.2% |
| `crew_hook.py` alone, `Bash` | 157.1 ms | 162.3 ms | +3.3% |

With no other session, the hook stops before Python and its shell command is the same text as in 1.9.0: the first two differences are noise.

Benchmark against `baseline/bench.json`, same machine label: no problem reported. `collector`: 23 fixtures, all at 1.0, as in the reference.
`loops`: 22 fixtures, all at 1.0, new since the reference. Import time 0.32 s against 0.78 s: not a gain to claim, the load of the machine
was not recorded for either run.

End-to-end tests, 15 passed and 4 expected failures on each: Windows 11 with Python 3.11, 49 s in two halves run side by side (77 s
and 115 s in one go for the two versions before); Linux (Kali in WSL) with Python 3.13, 30 s. **The CI itself had not run yet.**

### Estimated (rules that can be wrong)

| Measure | 2026-11-30 → 12-22 | 2026-12-23 |
|---|---|---|
| Reviewer runs per closure | 2.9 (15 closures) | 2.2 (32 closures) |
| Test, build and lint output, share of tool output in main sessions | 3.2% (931 calls) | 6.3% (1533 calls) |
| Commands repeated without an edit between them, main sessions | 2 of 698 | 3 of 1265 |

Work going round in circles (`loops`, 2026-12-23, about 520 sessions of all local projects): none found. Read in the widest way, 0.3% of the
tokens here, and 1.2% in a project of 2 sessions.

### Unknown

- **Tokens saved per validated task: not enough data.** The report finds 17 closed tasks with recorded periods and none before to compare with; 8 are
  needed on each side, on the same model.
- The two columns above do not compare V2 with what came before. The second one is the day V2 was built: other tasks, another main model
  (Opus 5.6 instead of Opus 5.5 and Sonnet 5.5), a single day, a newer collector format (3 instead of 2). The larger context is a fact of
  that day, not an effect of V2; nothing here shows that V2 lowers it either.
- Reopenings and regressions: a closed task counts as validated after 14 days, so not before 2027-01-06.
- Other projects: only this repository is measured.

## 4. Release 1.12.0

Date: 2027-01-01. Windows 11, Python 3.11, Claude Code 2.1.358, each install in a Claude configuration of its own. No model was called.

| Check | Result |
|---|---|
| Install from a local folder | passes; 1.9.0 is updated to 1.12.0 by `claude plugin update` |
| Back to 1.9.0 with the commands of [the reference](../reference.md#going-back-to-an-earlier-version) | passes, from 1.11.0 on GitHub |
| 1.9.0 on a project that holds V2 data (knowledge entry, `Risk:`, `Profile:`, `Context:`, `## Evidence`, settings) | passes: tasks and history readable, work started and closed (`test_going_back_to_1_9_0_with_v2_data`) |
| Installed package, project made from the template and project made by 1.9.0: `status`, `count`, one task from start to closure, `efficiency` | passes, by calling its scripts as the commands do |
| CI on `main` at `c4a40e2`, before the last four commits and this release: Linux and Windows, Python 3.11 and 3.13, mods | passes |

**Not run:** a real Claude session with this version: `/crew-init`, the `/crew-*` commands typed in the interface, a closure led by the model.

## 5. Reproduce

```bash
python -m pytest scripts/dev/test_v2_e2e.py -q                                        # needs the full Git history
python scripts/dev/test_v2_e2e.py                                                     # time of the guard
python scripts/dev/bench/run.py --compare docs/v2/baseline/bench.json
python crew/crew_tools.py telemetry snapshot --out <new file>.json --since 2026-12-23  # usage
```
