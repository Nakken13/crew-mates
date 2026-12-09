---
name: crew-version
description: Shows the installed crew-mates version (vX.X.X). Also triggers on — "/crew-version", "quelle version de crew", "which crew version".
allowed-tools:
  - Bash(python3 "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" version)
  - Bash(python "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" version)
---

Read-only. Version read when this skill loaded:

!`python3 "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" version || python "${CLAUDE_SKILL_DIR}/../crew-run.py" "${CLAUDE_PROJECT_DIR}" version || echo "CREW_ERROR: crew-run.py could not run (launcher missing or no python3/python)"`

Your whole answer is the line above, as plain text (e.g. `v0.3.1`, or
`unknown version` for a manual clone without plugin). Do not call any tool, not
even `echo`: the version is already read. Only if it starts with `CREW_ERROR:` (or shows a raw
command instead of a version), quote it, then run by hand:

```bash
ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"; PJ="${CLAUDE_PLUGIN_ROOT:-$ROOT}/.claude-plugin/plugin.json"
python -c "import json,sys; print('v'+json.load(open(sys.argv[1],encoding='utf-8'))['version'])" "$PJ"
```
