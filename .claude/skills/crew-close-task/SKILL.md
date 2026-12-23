---
name: crew-close-task
description: Closes a finished crew task — checks the boxes, runs review passes sized to the diff (quick / standard / deep), writes the history entry, produces the AI/DEV test checklists according to the project's test policy, strikes the task out of its batch. Also triggers on — "/crew-close-task", "cette tâche est finie", "clôture la tâche", "this task is done", "close the task".
---

Run the protocol defined in `crew/CLAUDE_CONTEXT/LIFECYCLE.md` § "Task management" (item
3) — skip no step. The passes in step 3 follow the size it picks, the tests
in step 5 the test policy; modularity is always required (see `crew/CLAUDE_CONTEXT/AGENTS.md`
if this project documents specific anti-patterns).

**Repo-root anchoring is mandatory**: every `crew/...` path in this skill is
resolved **from the repo root**, never from the current cwd. In a single-subtree
session (see `crew/CLAUDE_CONTEXT/LIFECYCLE.md` § Segmented AGENTS.md guides), the cwd
may be a subfolder — a relative `crew/...` path written as-is would create a
duplicate phantom `crew/` there instead of touching the root. Resolve the root
once at the start (`git rev-parse --show-toplevel` or equivalent) if it is not
already known — no need to re-check on every following `Read`/`Write`/`Edit`/`Bash`.

## Steps

1. Identify the relevant `crew/CURRENT_TASKS/<slug>.md` file (ask which one if
   several tasks are active and the user did not say).
2. **Run the pre-phase** (read-only, deterministic — one call gives steps 2-4's facts):

   ```bash
   ROOT="$(git rev-parse --show-toplevel)"
   HOOK="${CLAUDE_PLUGIN_ROOT:+$CLAUDE_PLUGIN_ROOT/scripts}"; HOOK="${HOOK:-$ROOT/crew}/crew_hook.py"
   CLAUDE_PROJECT_DIR="$ROOT" python "$HOOK" close <slug> --phase pre
   ```

   JSON: `unticked[]`, `size`, `code_lines`, `reasons[]`, `base`, `zone[]`,
   `files_in_zone[]`, `files_outside_zone[]`, `reviewer`. `ok: false` → read `error`.
   A batch branch also carries the commits of the batch's earlier tasks: when
   `base` would count them, rerun with `--base <ref>` (the commit before this
   task's work, e.g. the previous task's closure commit).
   Then check that **all** `- [ ]` actions are ticked: `unticked` not empty →
   **do not continue**: list them and stop there.
3. **Passes before closing, sized to the diff** (independent of the test
   policy level). The pre-phase's `size` is a **floor**: it is computed from the
   diff against the merge-base with `main` (`base`, or your `--base`; none → uncommitted work vs
   `HEAD`, flagged in `reasons`), counting **code and prompt lines only** (docs and
   tests in the same diff do not count; a `.md` under `skills/`, `agents/`,
   `crew/CLAUDE_CONTEXT/` or a `CLAUDE.md`/`AGENTS.md` is a prompt, any other
   `.md` is a doc). You may **raise** it (when two sizes fit, take the larger; the
   user can force one), **never lower** it.

   | Size | When | Passes |
   |---|---|---|
   | **quick** | Non-sensitive docs, copy, rename, typo, or < ~50 code/prompt lines | `verification-before-completion` + your own read of the diff |
   | **standard** | ≥ ~50 code/prompt lines; any change to a crew skill, persona or other prompt that gates behavior; dependency bumps | **One** `requesting-code-review` review dispatched to the crew reviewer agent with `model: "sonnet"` (see below), whose brief also asks for the cleanup angles (reuse, simplification, efficiency, modularity). No `simplify` |
   | **deep** | Hook or engine scripts, hooks config, auth / tokens / secrets / encryption, permissions or settings files, CI workflows, payments, data migration, or > ~400 code lines | `requesting-code-review` dispatched to the crew reviewer agent on the session model, then **one** cleanup run (see below) |

   **Reviewer agent:** `requesting-code-review` fills its `code-reviewer.md`
   template into a `general-purpose` subagent; use the crew reviewer agent
   (Read/Grep/Glob/Bash only) instead. Read that skill's `code-reviewer.md`,
   fill its placeholders, add the cleanup angles for **standard**, and pass the
   result as the `Agent` `prompt` — the template's own "You are a Senior Code
   Reviewer…" text is fine, the agent file is generic. `subagent_type`: the
   pre-phase's `reviewer` value; confirm it is in the Agent tool's agent-type
   list, else pick from that list — `"crew-mates:reviewer"` when the
   plugin serves the agents, `"reviewer"` when the project has local
   `.claude/agents/` copies (both listed → the local `reviewer`, it is the
   project's own copy). `model` per the size table. Fall back to
   `general-purpose` only if neither name is in that list. A `general-purpose`
   agent loads every tool schema, deferred MCP tool name and the full skill
   listing — measured ~55–59k tokens before it reads the diff; 6–8-tool
   personas measured ~14–17k, so the reviewer is expected around that.

   **Cleanup run** (deep only), after the corrections below: **one** new
   reviewer run, same `subagent_type`, session model, instead of the skill
   `simplify` and its 4 agents. Range, corrections included: `git add -- <files>`
   then `git diff <base> -- <files>` (no `base` → `<REVIEWED_HEAD>`), `<files>`
   including any file the corrections touched. Edit nothing until the report is
   back. Its brief, in this order:

   1. "Cleanup review, not a bug hunt. Read the diff once, then report on each
      of the four angles in turn."
   2. Checkout path, that diff command (generated mirrors excluded), task file
      with its scope limits.
   3. The angles: **reuse** (new code or test that re-implements an existing
      helper: grep for it and name it); **simplification** (derivable state,
      near-copies, dead code, stale comments, catch-all file: give the simpler
      form); **efficiency** (repeated I/O or process spawns, work under a lock or on a
      hot path: give the cheaper form); **altitude** (special case layered on
      shared code, symptom patched instead of its mechanism: give the more
      general change).
   4. "One section per angle, at most 5 findings each, most valuable first, and
      how many you left out: `file:line`, cost, exact replacement; `clean` if
      none. A finding that fits two angles goes in one. A Critical bug you come
      across: one line, first. Up to 800 words."

   Apply what is worth it, say what was skipped and why, rerun the tests. A
   Critical bug is fixed or rejected with a reason, checked by yourself, and
   named in the report.

   Why: each subagent starts from a large base context. Over 9 deep closures the
   4 agents cost ~117k cache-write tokens on average and more than a third of
   their findings were raised by two or more angles, but each angle found useful
   things alone: hence one run, four angles. Modularity is
   required at every size (no catch-all file, no logic duplicated in 2+ places
   without extraction).

   **Brief of the first pass**, in this order: requirement, acceptance criteria,
   checkout path and git range, constraints, test results (command + outcome).
   Keep the template's description factual. Your own justifications (why this
   approach, known trade-offs) come last, under `## Implementer's notes — read
   only after your own first assessment`.

   **Record what is reviewed** just before dispatching, in the checkout that
   holds the work (`git add` first: `git stash create` leaves untracked files
   out). `<files>` = this task's files:

   ```bash
   git add -- <files>
   REVIEWED=$(git stash create); echo "REVIEWED=${REVIEWED:-$(git rev-parse HEAD)} REVIEWED_HEAD=$(git rev-parse HEAD)"
   ```

   Keep both printed ids (shell variables do not survive to the next call) and
   edit nothing until the review is back. First range: `git diff <base>
   <REVIEWED> -- <files>` (no `base` → `<REVIEWED_HEAD>`).

   **After the corrections** (standard and deep; in deep, before the
   cleanup run, whose edits do not trigger this pass):

   - No finding → no second pass. Minor findings only → fix or decline them and
     check them yourself, no new run. Critical or Important finding rejected →
     no re-review for it, give the reason in the report.
   - At least one Critical or Important finding corrected → **one** re-review,
     limited to those findings and to the correction range. Same command for
     committed and uncommitted work, `<files>` now including any file the
     corrections touched or created:

     ```bash
     git add -- <files>
     if git merge-base --is-ancestor <REVIEWED_HEAD> HEAD; then git diff <REVIEWED> -- <files>; else echo FULL-REVIEW; fi
     ```

     Continue the same reviewer with `SendMessage` (its agent id) if it is still
     available: it already knows the task. Otherwise a new reviewer, same
     `subagent_type` and `model`; its brief: requirement and acceptance
     criteria, checkout path, findings and what was done about each, correction
     range, test results.
   - **Full second review** instead, only if: the command prints `FULL-REVIEW`
     (rebase or amend between the passes) or `main` was merged in, the
     corrections exceed half the lines of the first range (`--shortstat` on both
     ranges), or they touch a sensitive path (deep row) that the first range did
     not. Rerun the pre-phase for `base` and record new ids first.
   - Findings of the second pass: fix them and check them yourself. A **third
     pass** needs the user's agreement: say what remains open and ask.
4. **Commit the implementation**, once the step 3 passes are done and their
   feedback applied: `git status` to identify the files actually modified by
   **this task** (the one being closed — not another task lingering in parallel
   in the same checkout). The zone cross-check is already done by the pre-phase
   (rerun it if step 3 changed files): `files_in_zone` are committed as is; ask
   **only** about `files_outside_zone`, never silently include one. Then `git add -- <these files>` and `git commit --
   <these files>` (the scoped `git add` is needed for newly created files, which
   `git commit --` alone does not stage; never `-A`/`git add .`, never a bare
   `git commit`, never push). Distinct from and complementary to the automatic
   crew/ bookkeeping commit (step 5 below,
   `crew/crew_hook.py::auto_commit_closure`): do not recommit here the
   bookkeeping paths (`crew/CURRENT_TASKS/<slug>.md`, `HISTORY.md`, `TESTS/`,
   `CLAUDE_BATCH.md`, `INDEX.md`) already handled by that separate mechanism.
   Purely bookkeeping/crew doc task (no implementation file touched outside
   crew/) → explicit no-op: say so ("nothing to commit here").
5. Once the implementation commit is done (or its no-op noted):
   - **Decide the tests** (before writing the `HISTORY` entry, which carries
     the verdict): read `crew/CLAUDE_CONTEXT/TESTS_POLICY.md` and apply its
     level, grid, hesitation protocol and box cap — that file is the only source
     of these rules. **Missing** → project not yet migrated: historical behavior
     (`full`), nothing changes silently; add to the final report "Test policy
     missing: `/crew-update` to enable it".
   - If a checklist is decided: create `crew/TESTS/IA/<slug>.md` and/or
     `crew/TESTS/DEV/<slug>.md` according to the sorting criterion in
     `CLAUDE.md` (🤖/🔍 = the AI can run it alone; 🖱️ = a human action is really
     needed). Do not tick these tests at creation — validation is for a later
     session.
   - Delete `crew/CURRENT_TASKS/<slug>.md`.
   - Add an entry to `crew/CLAUDE_CONTEXT/HISTORY.md`: what, when, key
     files/commits, and the tests verdict defined by the policy (omitted for
     `none`).
   - **Do not strike the batch line**: the Stop hook does it
     (`finalize_closure` in `crew/crew_hook.py`) as soon as the task is gone from
     `CURRENT_TASKS/` AND has a `HISTORY` entry — in the exact `~~`slug.md`~~`
     form `prune_closed_batches` expects, idempotent. Never delete the line
     yourself (an orphan batch header would never be purged). Fallback: if
     after the turn the line is still not struck (HISTORY committed before the
     hook ran, hook off), strike it by hand.
5bis. **Remote claim**: nothing to do — with `remote_claims : true`, the same
   Stop hook releases it (`claims release <slug>.md --done`). Offline or failure
   → non-blocking: the claim expires on its own (8 h TTL). Release by hand only
   if the hook did not run: `python "$HOOK" claims release <slug>.md --done`
   (`$HOOK`: see `/crew-start` step 1).

6. **Integrate the batch worktree**, if the session works from a
   `../<repo-name>-batch-<slug>/` worktree on the `crew/batch-<slug>` branch
   (physical isolation set up by `/crew-start`, see
   `docs/superpowers/specs/2026-08-22-worktree-batch-isolation-design.md`).
   One call, **from the main checkout** (`cd` there first, `ROOT` = the main checkout; the
   script refuses a shell inside the worktree it must remove) (`$HOOK`: see step 1):

   ```bash
   CLAUDE_PROJECT_DIR="$ROOT" python "$HOOK" close <slug> --phase post
   ```

   JSON `{ok, integrated, remaining[], conflicts[], reason, warnings[]}`. The
   script does the rebase/merge/removal itself (strictly local, no `git fetch`):
   - `remaining` not empty → other tasks of the batch are still in
     `CURRENT_TASKS/` or `PAUSED/`: nothing touched, the worktree stays in use.
   - `integrated: true` → rebased on main, fast-forwarded, worktree removed and
     branch deleted. `cd` back to the main checkout before continuing.
   - `conflicts` not empty → the rebase was aborted, worktree and branch intact:
     list those files to the user for manual resolution. Do not edit
     `crew_lock.json` by hand (`crew_hook.py` cleans it on Stop/SessionEnd) —
     the code work is done even if the integration is not yet.
   - `ok: false` otherwise (`reason`: dirty/untracked worktree, shell inside it,
     main checkout off `main`, failed fast-forward, non-conflict rebase failure) → nothing was merged; report it, do not force.
7. Report: implementation files/commit (step 4, or its noted no-op), what was
   written to history, test files created (IA/DEV), batch updated, and the fate
   of the batch worktree (kept because batch not finished / merged and removed /
   conflict left for manual resolution).

## What this skill does not do

- Never ticks actions on the user's behalf to close faster — if actions remain
  unticked, it stops and says so.
- Never runs fewer passes than the size step 3 picks (unless the user forces
  one), nor skips the modularity requirement.
- Does not generate a checklist "by reflex": `TESTS_POLICY.md` decides.
- Does not default a test to `IA/` — applies the real criterion (does the AI
  have what it needs to run it itself?), not convenience.
- Never deletes a batch worktree/branch while another task of the same batch is
  still in `crew/CURRENT_TASKS/`.
- Never resolves a rebase conflict automatically — aborts cleanly and reports
  it, never discards the worktree's work.
- Never commits the implementation outside the step 4 scoping (never a bare
  `git commit` or `git add -A`/`git add .`).
