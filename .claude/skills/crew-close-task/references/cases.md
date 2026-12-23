# Closing a task: cases that most closures do not meet

Read only the section that `SKILL.md` names.

## Cleanup run

After the corrections and their re-review, if any: **one** new reviewer run, same
`subagent_type` and `effort`, on the session model (not the skill `simplify`). Range, corrections included: `git add -- <files>`
then `git diff <base> -- <files>` (no `base` → `<REVIEWED_HEAD>`), `<files>` with any
file the corrections touched. Edit nothing until the report is back. Its brief, in
this order:

1. "Cleanup review, not a bug hunt. Read the diff once, then report on each of the
   four angles in turn."
2. Checkout path, that diff command (generated mirrors excluded), task file with its
   scope limits.
3. The angles: **reuse** (new code or test that re-implements an existing helper: grep
   for it and name it); **simplification** (derivable state, near-copies, dead code,
   stale comments, catch-all file: give the simpler form); **efficiency** (repeated I/O
   or process spawns, work under a lock or on a hot path: give the cheaper form);
   **altitude** (special case layered on shared code, symptom patched instead of its
   mechanism: give the more general change).
4. "One section per angle, at most 5 findings each, most valuable first, and how many
   you left out: `file:line`, cost, exact replacement; `clean` if none. A finding that
   fits two angles goes in one. A Critical bug you come across: one line, first. Up to
   800 words."

Apply what is worth it, say what was skipped and why, rerun the tests. These edits do
not trigger a re-review. A Critical bug is fixed or rejected with a reason, checked by
yourself, and named in the report.

## Knowledge entry

One entry, written by you, no extra agent, before the commit. `<two lines>` = the `ROOT`
and `HOOK` lines of step 2. No `crew_tools.py` next to `$HOOK` (older engine) → skip it.

```bash
<two lines>
CLAUDE_PROJECT_DIR="$ROOT" python "$(dirname "$HOOK")/crew_tools.py" knowledge add - <<'EOF'
{"category": "root-cause", "body": "<what, and why it matters>", "sources": ["<path>"], "task": "<slug>"}
EOF
```

`category`: `decision`, `rule`, `root-cause`, `failed-approach`, `solution` or
`environment`. Refused as already known → nothing to add. Commit the file at `path` with
the implementation, without asking although it is outside the zone. `path` outside this
checkout, or ignored by Git → leave it where it is.

## Re-review

**One** re-review (in `deep`, before the cleanup run), limited to the corrected Critical
and Important findings and to the corrections. Same command for committed and
uncommitted work, `<files>` with any file the corrections touched or created:

```bash
git add -- <files>
if git merge-base --is-ancestor <REVIEWED_HEAD> HEAD; then git diff <REVIEWED> -- <files>; else echo FULL-REVIEW; fi
```

Continue the same reviewer with `SendMessage` (its agent id) if it is still available:
it knows the task. Otherwise a new one, same `subagent_type`, `model` and `effort`; its
brief: requirement and acceptance criteria, checkout path, findings and what was done
about each, correction range, test results.

**Full second review** instead, only if one of these is true. Rerun step 2 for `base`
and record new ids first.
- The command prints `FULL-REVIEW` (rebase or amend between the runs), or `main` was
  merged in.
- The corrections exceed half the lines of the first range (`--shortstat` on both).
- They touch a path that makes `size` `deep` (`reasons`) and that the first range did
  not touch.

Findings of the second run: fix them and check them yourself. A **third run** needs the
user's agreement: say what remains open and ask.

## Not integrated

`--phase post` works on local branches only and never leaves a half-done merge.
- `conflicts` not empty → give the user `reason` and the files; they resolve them. Never
  resolve them on your own, never discard the work of the worktree. The task is
  closed all the same: say that it is not on `main` yet.
- Uncommitted files, and they are only the bookkeeping of step 5 (task file, `HISTORY.md`,
  `TESTS/`): the project tracks `crew/` in Git, and the Stop hook does not commit in a
  worktree. Commit them there by path (`git add -- <files>`, `git commit -- <files>`),
  rerun. Once merged, apply § Hook did not run to every task closed in this worktree: the
  hook only acts on an uncommitted history entry.
- Any other `ok: false` → nothing was merged: report `reason`. Fix only what is yours,
  rerun once, never force.

Never remove a worktree or a branch by hand while another task of its batch is in
`CURRENT_TASKS/` or `PAUSED/`, and never edit `crew_lock.json`: the hook cleans it.

## No script

The engine has no `close` command, or it fails on every run. By hand:
- Unticked actions: read the task file. One `- [ ]` left → stop.
- Files: `git status` and the diff against the merge-base with `main`. Compare them with
  the `Zone :` line, ask about each file outside it.
- Size, on code and prompt lines (docs and tests do not count; a `.md` under `skills/`,
  `agents/`, `crew/CLAUDE_CONTEXT/`, a `CLAUDE.md` or `AGENTS.md` is a prompt). Two sizes
  fit → the larger one.

  | Size | When |
  |---|---|
  | `quick` | non-sensitive docs, copy, rename, typo, or less than about 50 lines |
  | `standard` | about 50 lines or more; any crew skill, persona or prompt that gates behavior; dependency bump |
  | `deep` | hook or engine scripts, hooks config, auth, tokens, secrets, encryption, permissions or settings files, CI, payments, data migration, or more than about 400 lines |
- Worktree: leave it and its branch as they are, tell the user it is not integrated.

## No test policy

`crew/CLAUDE_CONTEXT/TESTS_POLICY.md` is missing: the project was not migrated. Keep its
historical behavior, level `full` (a checklist at every closure), and add to the report:
"Test policy missing: `/crew-update` to enable it".

## Hook did not run

The next turn still shows the task line not struck in `crew/CLAUDE_BATCH.md` (hook off,
`HISTORY.md` ignored by Git, or committed before it ran): replace `` `slug.md` `` with `` ~~`slug.md`~~ ``,
never delete the line, or its batch is never purged. Remote claim still held:
`python "$HOOK" claims release <slug>.md --done`; offline → it expires after 8 h.
