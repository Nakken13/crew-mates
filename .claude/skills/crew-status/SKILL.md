---
name: crew-status
description: Read-only report of the crew state — active batches and zones, tasks in progress, unticked AI tests, unclassified TODO. Also triggers on — "/crew-status", "où en est le projet", "état des batchs", "project status", "batch status".
allowed-tools:
  - Bash(python3 "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" status)
  - Bash(python "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" status)
---

Read-only — modifies no file. The computation is done by a deterministic script;
this skill presents its result. Complements the `Stop` hook (discreet stderr
output) with an on-demand view.

## Engine output (`crew_hook.py status`, run when this skill loaded)

!`python3 "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" status || python "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" status || echo "CREW_ERROR: crew-run.py could not run (launcher missing or no python3/python)"`

1. The block above is already the script's JSON — **no Bash call needed**.
   Only if it starts with `CREW_ERROR:` (or shows a raw command instead of
   JSON), quote that error line to the user, then run it by hand (plugin: the
   plugin's `scripts/crew_hook.py`; manual clone: `crew/crew_hook.py`):

   ```bash
ROOT="$(git rev-parse --show-toplevel)"; HOOK="${CLAUDE_PLUGIN_ROOT:+$CLAUDE_PLUGIN_ROOT/scripts}"; HOOK="${HOOK:-$ROOT/crew}/crew_hook.py"
CLAUDE_PROJECT_DIR="$ROOT" python "$HOOK" status
```

   JSON output: `active_batches`, `zone_overlaps`, `current`, `paused`,
   `tests_ia_unchecked`, `todo_orphans`, `bootstrap_pending` (+ `placeholders`: unresolved
   `<...>` lines, scanned in-process), `orphan_worktrees`, `never_ticked`
   (`{unticked, ticked}` when unticked > 2x ticked under `crew/TESTS/{IA,DEV}`
   at `TESTS_POLICY.md` level `full`, else null) and **`report`**: the
   already-rendered markdown (overlaps as violated invariant, `done/total`,
   fixed hints).

2. Answer by displaying **`report` as is**, nothing else (no rewording, no
   extra `grep`). Never act on it: an orphan worktree is cleaned up by the user,
   the `light` switch is only a suggestion.

## What this skill does not do

- Writes, moves, ticks nothing — pure reporting.
- Does not replace `/crew-new-task` / `/crew-close-task` to act.
