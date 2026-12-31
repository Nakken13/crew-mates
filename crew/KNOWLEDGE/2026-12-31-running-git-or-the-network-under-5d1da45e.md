---
category: failed-approach
status: active
confidence: medium
created: 2026-12-31
verified: 2026-12-31
commit: 8a1b28b09ca4a7bf28d53a3f444a10676b5bf44c
branch: crew/batch-v2-release
task: fix-start-twice-loses-lock
sources:
  - {"path": "crew/crew_hook.py", "blob": "4521b62ce0357cdf4b22e22e3c26ee78ce261073"}
---
Running Git or the network under LocksMutex does not protect them: the mutex waits 2 s at most, then the others go on without it (git worktree remove took 5 s on 10,000 files). Undoing a start that way gave another session a worktree that was being removed. Keep the lock itself, under a temporary owner, until the slow part has ended (_undo_start).
