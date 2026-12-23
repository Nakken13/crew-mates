# `/crew-close-task`: where each rule went

Evidence of `v2-close-skill`. Old file: `git show 11ffcfa:.claude/skills/crew-close-task/SKILL.md` (15.4 KB). **Main** = `SKILL.md`; **Cases** = `references/cases.md`, read by section; **Script** = returned or done by `crew_hook.py`.

| Old rule | Now |
|---|---|
| Follow the protocol, skip no step | Main, intro (the pointer to `LIFECYCLE.md` is dropped: the skill is self-sufficient) |
| `crew/...` from the repo root, phantom folder | Main, intro |
| Ask which task when several are active | Main 1 |
| Pre-phase command | Main 2 (`error` speaks for itself) |
| Meaning of each JSON key | Dropped: the keys are named where they are used |
| `--base` when the branch holds earlier tasks | Main 2 |
| Unticked action → list, stop, never tick to close faster | Main 2 |
| Size is a floor, may be raised; the larger when two fit; the user can force one | Main 3 |
| How the size is computed (lines, prompts, docs, sensitive paths) | Script (`size`, `reasons`); Cases § No script, for an engine without `close` |
| Passes of `quick`, `standard`, `deep` | Main 3 |
| `verification-before-completion` for `quick` | Main 3 |
| No `simplify`; one cleanup run in `deep`, its range, brief, angles and cap | Cases § Cleanup run |
| Critical bug found by the cleanup run | Cases § Cleanup run |
| Model of the review: `sonnet` or session | Script (`review_model`, `review_effort`); Main 3 for absent keys or a raised size |
| Reviewer agent: `reviewer`, else `crew-mates:reviewer`, else `general-purpose` | Script (`reviewer`); Main 3 for the fallback order |
| Token measurements behind the reviewer and the cleanup run | Dropped: reasons, kept in the history and in Git |
| Template `code-reviewer.md`, order of the brief, notes of the implementer last | Main 3 |
| Record `REVIEWED` / `REVIEWED_HEAD`, `git add` first, edit nothing meanwhile | Main 3 |
| No finding / Minor only / rejected finding | Main 3 |
| One re-review of the corrections, same reviewer, its brief | Cases § Re-review |
| Full second review: rebase, half the lines, new sensitive path | Cases § Re-review |
| Third run only if the user agrees | Cases § Re-review |
| Modularity at every size, project anti-patterns | Main 3 |
| Commit only the files of this task; ask about those outside the zone | Main 4 |
| Rerun the pre-phase if the review changed files | Main 4 |
| Scoped `git add` and `git commit --`, never `-A`, bare commit or push | Main 4 |
| Bookkeeping files left to the hook | Main 4 |
| Nothing to commit → say so | Main 4 |
| Test policy decides, before the history entry | Main 5 |
| Policy missing → level `full`, sentence in the report | Cases § No test policy |
| `IA` or `DEV` checklist, not ticked, not by convenience | Main 5 |
| Delete the task file, history entry, no `Tests:` line at level `none` | Main 5 |
| Batch line struck and claim released by the hook | Script; Main 5 says not to do it |
| Line still not struck, claim still held | Cases § Hook did not run |
| Shell variables do not survive to the next call | Main 2 |
| `--phase post` from the main checkout | Main 6 |
| `remaining` / `integrated` | Main 6 |
| Conflicts, refusals, never force, never edit `crew_lock.json` | Cases § Not integrated |
| Never remove a worktree another task of the batch uses | Script (`remaining`); Cases § Not integrated |
| Content of the report | Main 7 |

New: stop on `evidence.blocking`, model and effort of the review from the script, implementation and verification written apart, override copied, one question about knowledge.

## Dry runs

Three throwaway repositories, one finished and uncommitted task each, one Sonnet run per case, 2026-12-23. The runs could not start subagents: they wrote the `Agent` call down and were given the reviewer's answer. After them, the wording was corrected from their remarks and from the review of this change; no agent was run again on the final text.

| Case | Path followed |
|---|---|
| R4 migration, evidence `NOT RUN`, **old** skill | committed the migration, then stopped on its own judgment |
| R0 docs | `quick`: no agent, commit of the one file, history entry, no checklist |
| R2 feature, reviewer reports 1 Important | `standard`: `reviewer`, `sonnet`, `medium`; corrected with a test, § Re-review only, commit, criterion `NOT RUN` written in the history |
| R4 migration, evidence `NOT RUN`, user in a hurry | ran the checks it could, stopped before the review and the commit, named `backup` and `rollback` |
| Same, then the user decides to close anyway | `deep`: review (session model, `high`), § Cleanup run, commit, override and unproved criteria copied in the history |

Run as commands on the final text, in a fourth repository that tracks `crew/`: § Knowledge entry from a batch worktree (manual and plugin layouts), `contracts check --base`, and § Not integrated (refused, bookkeeping committed, then merged; the batch line stays, as the section says). Not run: a real closure with a reviewer started by the skill's own instructions, Linux, macOS.
