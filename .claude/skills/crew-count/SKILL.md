---
name: crew-count
description: Read-only report — how many CLAUDE_BATCH.md batches can be launched in parallel (active, launchable, excluded for overlap). Also triggers on — "/crew-count", "combien de Claude en parallèle", "how many Claudes in parallel".
allowed-tools:
  - Bash(python3 "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" count)
  - Bash(python "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" count)
---

Read-only — modifies no file. The computation is done by a deterministic script;
this skill only presents its result.

## Engine output (`crew_hook.py count`, run when this skill loaded)

!`python3 "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" count || python "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" count || echo "CREW_ERROR: crew-run.py could not run (launcher missing or no python3/python)"`

1. The block above is already the script's JSON — **no Bash call needed**.
   Only if it starts with `CREW_ERROR:` (or shows a raw command instead of
   JSON), quote that error line to the user, then run it by hand (plugin: the
   plugin's `scripts/crew_hook.py`; manual clone: `crew/crew_hook.py`):

   ```bash
ROOT="$(git rev-parse --show-toplevel)"; HOOK="${CLAUDE_PLUGIN_ROOT:+$CLAUDE_PLUGIN_ROOT/scripts}"; HOOK="${HOOK:-$ROOT/crew}/crew_hook.py"
CLAUDE_PROJECT_DIR="$ROOT" python "$HOOK" count
```

   JSON output: `launchable_count`, `launchable[]` (`name`, `zone`, `remaining`,
   `task` = session title), `active[]`, `excluded[]`, `placeholders[]` and
   **`report`**: already-rendered markdown text (exact number + title/batch/zone
   table + active/excluded in one line). Collab mode (`/crew-collab`): only your
   tasks count — other devs' TODO tasks are left out and batches held by their
   remote claims (task or zone) are `excluded` (local view, no fetch).
   `blocked[]`: batches whose every remaining task has a `Blocked by:` line
   naming a still-open task (`blocked_by` = task → blockers); they reserve no zone.

2. Answer by displaying **`report` as is**, nothing else (no rewording, no
   reminder of the rules). Each title in the "Session title" (session title)
   column is the slug of the task to give the terminal (`/rename` or first
   message); `/crew-start` resumes it.

## What this skill does not do

- Writes nothing, starts no task (user's decision or `/crew-start`), does not
  recategorize `Unsorted`.
