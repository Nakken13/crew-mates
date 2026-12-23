---
name: crew-close-task
description: Closes a finished crew task — checks the boxes, runs review passes sized to the diff (quick / standard / deep), writes the history entry, produces the AI/DEV test checklists according to the project's test policy, strikes the task out of its batch. Also triggers on — "/crew-close-task", "cette tâche est finie", "clôture la tâche", "this task is done", "close the task".
---

Close one finished task: the script gives the facts, you judge. Do every step, in order.

`CASES` = `${CLAUDE_SKILL_DIR}/references/cases.md` (path not resolved: Glob
`**/crew-close-task/references/cases.md` in the project, then in `~/.claude/plugins`).
Read a section of it only when a step names it.

Every `crew/...` path starts at the repo root: one written from a subfolder creates
a phantom `crew/` there.

## Steps

1. **Task**: `crew/CURRENT_TASKS/<slug>.md`. Several active and the user named
   none → ask.
2. **Facts** (read-only). Shell variables do not survive: repeat the first two
   lines in every later call that uses `$ROOT` or `$HOOK`.

   ```bash
   ROOT="$(git rev-parse --show-toplevel)"
   HOOK="${CLAUDE_PLUGIN_ROOT:+$CLAUDE_PLUGIN_ROOT/scripts}"; HOOK="${HOOK:-$ROOT/crew}/crew_hook.py"
   CLAUDE_PROJECT_DIR="$ROOT" python "$HOOK" close <slug> --phase pre
   ```

   - No `close` command → `CASES` § No script. A key
     named below is absent (older engine) → skip its rule.
   - The branch holds earlier tasks, or this work is already committed on `main` →
     rerun with `--base <commit before this work>`. `base == HEAD` in `reasons` is
     normal while nothing is committed.
   - `unticked` not empty → **stop** and list them. Never tick one to close faster.
   - `evidence.blocking: true` → run the missing checks you can run now and write
     their real result under `## Evidence`. `crew_tools.py contracts check <slug>`
     (next to `$HOOK`, same `--base`) lists the criteria and the proofs each
     accepts. Left: only criteria that accept `review` → step 3. Any other left →
     **stop before the review and the commit**: say what is not proved and what
     each needs. Only the user can decide to close anyway; then write their
     reason in the task: `Evidence override: <reason>`.
   - `evidence.warnings`, or criteria in `missing` without `blocking` → prove what
     is quick to prove; the rest goes to "Not verified" (step 5).
3. **Review.** `size` is a floor: raise it when in doubt, lower it only if the
   user says so. At every size: no catch-all file, no logic written twice, none of
   the anti-patterns of `crew/CLAUDE_CONTEXT/AGENTS.md`.
   - `quick`: `verification-before-completion`, then your own read of the diff.
   - `standard`: one reviewer run, cleanup angles included (reuse,
     simplification, efficiency, modularity).
   - `deep`: one reviewer run, the corrections, then `CASES` § Cleanup run.

   Just before a reviewer run, record what it reviews, in the checkout that holds
   the work (`<files>` = the files of this task):

   ```bash
   git add -- <files>
   REVIEWED=$(git stash create); echo "REVIEWED=${REVIEWED:-$(git rev-parse HEAD)} REVIEWED_HEAD=$(git rev-parse HEAD)"
   ```

   Note both ids, edit nothing until the report is back. The `Agent` call:
   - `subagent_type`: `reviewer` of step 2. Not in the tool's list →
     `reviewer`, `crew-mates:reviewer`, last `general-purpose`.
   - `model`: `review_model` (`inherit` → leave `model` out); `effort`:
     `review_effort`, if the tool has it. Size raised, or keys absent →
     `standard`: `sonnet`, `deep`: leave `model` out.
   - `prompt`: the `code-reviewer.md` template of the skill
     `requesting-code-review`, filled in this order: requirement, acceptance
     criteria, checkout path and range (`git diff <base> <REVIEWED> -- <files>`;
     no `base` → `<REVIEWED_HEAD>`), constraints, test results (command and
     outcome), criteria the review must prove. Facts only; your own reasons come
     last, under `## Implementer's notes — read only after your own first assessment`.

   Then: Critical or Important finding corrected → `CASES` § Re-review. Minor
   ones → fix or decline, check them yourself. Rejected → give the reason in the
   report. No finding → no second run. Task with a `Profile:` → write under
   `## Evidence` what the review proved or refuted.
4. **Commit** the files this task changed (`git status`), not those of another task
   in the same checkout. First rerun step 2 if it was blocking, or if files or
   evidence changed; `evidence.blocking` true → stop as in step 2.
   - **Knowledge**: did this task reveal a cause, a rule or a dead end that the
     code does not show? Most tasks: no, add nothing. Yes → `CASES` § Knowledge entry.
   - `files_in_zone` are committed; ask about each of `files_outside_zone`.
   - `git add -- <files>` then `git commit -- <files>`. Never `-A`, `.`, a commit
     without paths, or a push. Leave out the task file, `HISTORY.md`, `TESTS/`,
     `CLAUDE_BATCH.md`, `INDEX.md`: the Stop hook commits them.
   - Nothing changed outside `crew/` bookkeeping → say "nothing to commit".
5. **Record.**
   - Tests: apply `crew/CLAUDE_CONTEXT/TESTS_POLICY.md` (missing → `CASES` § No
     test policy). It alone decides on a checklist: `crew/TESTS/IA/<slug>.md` for
     what the AI can run itself, `crew/TESTS/DEV/<slug>.md` for what needs a
     human. Boxes stay unticked.
   - Entry in `crew/CLAUDE_CONTEXT/HISTORY.md`, every line filled (no
     `Tests:` line at policy level `none`):

     ```
     ## <slug> — <YYYY-MM-DD>
     What: <what changed, and why this way if not obvious>
     Key files/commits: <…>
     Implementation: complete | partial — <what is left>
     Verification: <commands run on the final code, results>. Not verified: <… | nothing>
     - <criterion>: <STATUS> — <reason>      ← each evidence line that is not PASS or NOT APPLICABLE
     <evidence.history_line, word for word>  ← only if not null
     Review: <size>. <1 Important, 2 Minor, what was done | no finding>
     Tests: <verdict asked by the policy>
     ```
   - Delete `crew/CURRENT_TASKS/<slug>.md`. The Stop hook strikes the batch line
     and releases the remote claim; do neither yourself. Not done at the next
     turn → `CASES` § Hook did not run.
6. **Integrate**, if the work is in a batch worktree. From the main checkout
   (`cd` there, `ROOT` = that folder): same command with `--phase post`.
   - `integrated: true` → stay in the main checkout. `remaining` not empty → the
     worktree stays, other tasks need it. `warnings` → report them.
   - `conflicts`, or `ok: false` → `CASES` § Not integrated.
7. **Report**: commit, implementation status, verification status (never one for
   the other), findings rejected, history, checklists, what became of the worktree.
