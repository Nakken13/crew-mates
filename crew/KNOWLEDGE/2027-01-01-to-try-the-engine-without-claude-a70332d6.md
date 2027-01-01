---
category: rule
status: active
confidence: medium
created: 2027-01-01
verified: 2027-01-01
commit: efb2db37a5007f4976fbcf9006bad333b02ce2eb
branch: crew/batch-v2-release
task: fix-writes-in-a-crew-folder-that-is-not-a-project
sources:
  - {"path": "crew/crew_hook.py", "blob": "c4a74b4967c9d95f0c276127802fa182172a5654"}
---
To try the engine without CLAUDE_PROJECT_DIR, start a copy of it placed outside this repository. crew_hook.py then takes the folder that contains it for the project: run from this repository, it works on the real one and, in a worktree, on the locks and the ignore list of the main checkout (`collab off` deletes that list). The current folder changes nothing for crew_hook.py.
