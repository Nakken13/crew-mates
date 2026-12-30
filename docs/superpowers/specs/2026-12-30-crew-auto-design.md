# `/crew-auto`: chain the tasks without typing `/clear` and `/crew-start`

Approved on 2026-12-30. Small change: one engine module, one mod.

## Why

Once the tasks exist, the user spends their time typing `/clear`, `/caveman`, `/crew-start` between two tasks. They want
to step in only when a session stops on a question. (`/caveman` needs nothing: its plugin turns itself back on at every
session start, `/clear` included.)

## Goals

- `/crew-auto`, typed once per terminal, chains `/clear` then `/crew-start` each time a task is really closed.
- Explicit signals: the engine says **what happened**, the mod decides **what to do** from one table. No guess from the
  text of an answer.
- When in doubt, wait. A chain that stops for nothing costs one command; a wrong `/clear` costs the context of a task.

Non-goals: answering questions or permissions, choosing tasks (that stays `next-task`), running several terminals,
pushing. Anti-goal: a loop that burns quota with nobody watching.

## Approaches

1. **Mod in the session** (picked): the user keeps their session, questions and permissions show as usual.
2. Outside script running `claude -p "/crew-start"` in a loop: hard to take over on a question.
3. One subagent per task from one session: the main context keeps growing, questions come back poorly.

## Signals

`crew_tools.py signals next --session <id>` (new module `crewlib/signals.py`, read-only) prints one signal. It reads the
task events already recorded per session (`crewlib/events.py`), the crew folders and `next-task`. Nothing new is stored.

| Signal | Said when | Reaction of the mod |
|---|---|---|
| `NO_TASK` | the session never opened a task | wait |
| `TASK_OPEN` | a task it opened is still open (question, blocker, background work) | wait |
| `TASK_PAUSED` | its last task went to `PAUSED/`, or was given up | wait, notify |
| `TASK_NOT_MERGED` | closed, but still open in the main checkout, or commits or uncommitted files of its branch are not there | stop, notify |
| `QUEUE_EMPTY` | closed, nothing can be started (`reason`: why) | stop, notify |
| `TASK_DONE` | closed, another task can be started | `/clear`, then `/crew-start` |

Three more come from Claude Code itself and are named by the mod: `USER_STOP` (Esc or an interrupted turn: stop),
`TURN_FAILED` (API error, refusal: stop, notify), `QUOTA_HIGH` (5-hour window at 90 % or more when a task would start: stop,
notify). A signal the mod does not know, or an engine that does not answer, means wait.

A branch kept because another task of its batch is in progress is not "not merged": it is merged with the last one. Where
Git follows `crew/`, the main checkout still shows the closed task until then: `TASK_NOT_MERGED`, since `next-task` would
offer it again. Every task closed by the session is checked, not only the last one.

"Wait" keeps the mode on: the user answers, the task ends, the chain goes on. "Stop" turns it off.

## Behavior

- `/crew-auto` or `/crew-auto on` turns it on and says what the signal is now; if no task was opened yet, it runs
  `/crew-start`; if the last one is closed or paused, it goes on with the next. `/crew-auto off` turns it off. `/crew-auto status` says where it stands.
- The signal is read at the end of each turn of the main conversation, never of a subagent.
- `/clear` waits 5 s after the closure, then until the session is idle. A draft in the prompt box, or a prompt sent since
  the closure (even queued during the closing turn), puts the chain on hold until `/crew-auto` is typed again. A
  background task that wakes the session only delays it.
  The closed conversation stays available through `/resume`.
- Band above the prompt while on: `🔁 auto · 3 done`.
- The state is in memory: a restart or a plugin reload turns the mode off.
- No endless loop: only `TASK_DONE` chains, and each one needs a new closure made by the new session.

## Constraints

- The mods never start a model turn on their own ("0 LLM calls"). `/crew-auto` is the one exception, off until typed.
- `crew/crew_hook.py` is held by the batch `v2-release`: nothing here changes it.
- Several terminals: the locks of `start` already prevent two sessions from taking the same task.

## Checked live before writing (2026-12-30, Claude Code 2.1.358, Windows, headless, no model request sent)

A mod ran `/clear` then a plugin skill, twice in a row, after the end of a turn. `/clear` gives a new session id, fires
`SessionStart` with `source: clear`, and keeps the variables of the mod. The `Stop` hook ends before `turn.complete`, so
the closure is recorded when the signal is read. Not checked: the interactive terminal.

After the build, same conditions, with this plugin and a made-up model: `/crew-auto` typed once ran two tasks of two
batches, with one `/clear` between them, then stopped on `QUEUE_EMPTY`. A prompt sent during the 5 s, or during the
closing turn, held the chain until `/crew-auto` was typed again.

## Left to the builder

Wording of the messages, layout of the code, how the Python launcher is found (reuse `runPluginReport`).
