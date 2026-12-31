<div align="center">

<img src="./media/crew-mates-logo.png" alt="crew-mates logo" width="260" />

# crew-mates

**Run several Claude Code sessions on one repo without them stepping on each other.**

Tasks live as Markdown files, every new session knows what is in progress, and a hook refuses writes that would collide. Specialist agents (CEO, architect, designer, SEO…) are on call, and you can run them in parallel.

[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](./LICENSE)
[![Version](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2FNakken13%2Fcrew-mates%2Fmain%2F.claude-plugin%2Fplugin.json&query=%24.version&label=version&color=blue)](./CHANGELOG.md)
[![CI](https://github.com/Nakken13/crew-mates/actions/workflows/ci.yml/badge.svg)](https://github.com/Nakken13/crew-mates/actions/workflows/ci.yml)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen.svg)](#3-what-is-in-the-box)
[![Zero-Token Mods: 12](https://img.shields.io/badge/zero--token%20mods-12-00C4B4.svg)](#-zero-token-mods)
[![Built for Claude Code](https://img.shields.io/badge/built%20for-Claude%20Code-5A45FF.svg)](https://github.com/anthropics/claude-code)

**[Quick start](#-quick-start)** · **[How it works](#-how-it-works)** · **[Specialist agents](#-a-crew-of-specialists)** · **[Commands](#-commands)** · **[What it saves](#-what-crew-mates-saves-and-how-to-check-it)** · **[Zero-Token Mods](#-zero-token-mods)** · **[Team mode](#-optional-several-devs-on-one-repo)** · **[Troubleshooting](#-troubleshooting)** · **[FAQ](#-faq)**

</div>

---

crew-mates is a plugin for [Claude Code](https://github.com/anthropics/claude-code). It gives your project a small, plain-text task system (a `crew/` folder of Markdown files) and the guard rails you need once you run more than one Claude Code session at a time.

- **A crew of 7 specialist agents** you can consult in parallel, plus parallel sessions that work in separate git worktrees.
- **No server, no database to install, no account.** Tasks are files you can `diff` and review in a pull request.
- **Install in one command, working in five minutes.**
- **Free and MIT licensed.**

<br>

## 🧩 Why

| Problem | What crew-mates does about it |
|---|---|
| 🧠 **Session amnesia.** Every new Claude Code session starts blind: what is done, what is half done, why a decision was made. | Tasks and decisions live in `crew/`. A hook injects a short digest at session start, so Claude already knows what is going on. |
| 💥 **Silent collisions.** Two sessions on the same repo will happily edit the same file at the same time. | Each batch of work gets its own git worktree, and a hook refuses a write into a zone another session has locked. |
| 🎯 **One generalist for every decision.** A product call, a technical trade-off and a UX choice need different expertise. | 7 specialist agents, each with its own role and answer format, that Claude can consult in parallel. |
| 🕶️ **Flying blind.** You do not see your prompt cache about to expire, your context filling up, or how far a batch is. | 12 zero-token mods draw live status bands and side panes right in the Claude Code UI, without spending an LLM token. |

<br>

## 🎭 A crew of specialists

crew-mates ships **7 specialist agents** (Claude Code subagents, called *personas* elsewhere in the docs). An eighth, read-only `reviewer`, is not a persona: `/crew-close-task` uses it for its review passes. Each has its own role, its own tools and its own answer format, so a product call, a technical trade-off and a UX choice get an expert's framing instead of a generalist guess. Claude calls them when a decision has at least two real options in their domain, or when you ask for one by name.

| Agent | Ask it when | You get |
|---|---|---|
| `ceo` | Prioritising, cutting scope, "is this worth building?" | A recommendation framed in ROI and risk. |
| `manager` | A request must be broken into trackable work. | Task files and batches (writes only under `crew/`). |
| `architect` | Choosing a library or pattern, refactor now or later. | The trade-offs and a pick. |
| `designer` | A UX decision with real ambiguity (flows, onboarding, specs), or choosing components. | Concrete specs and a critique, plus the `ux-intuitive` deliverables: color roles, button system, motion, emotion map, zero-thinking checklist. |
| `comms` | Landing copy, emails, posts, brand voice. | Ready-to-use copy. |
| `social` | Organic social distribution. | Platform, format, cadence and a test plan. |
| `seo` | Search, store or AI-answer visibility. | Keywords, indexability, listing and a test plan with thresholds. |

Most agents are read-only advisers (`designer` can write, but only in a temporary sandbox where it tries components). `manager` writes task files under `crew/` and `comms` writes copy; none of them implements your feature.

`manager`, `comms`, `social` and `seo` run on Sonnet (`model: sonnet`, a fraction of Opus's price); `ceo`, `architect` and `designer` inherit your session model, because their calls need the strongest judgment.

### Run them in parallel

They are regular Claude Code subagents, so Claude can consult several at the same time and keep working while they answer. For example:

```text
Ask architect and designer in parallel: should we add paid plans with Stripe this month? Then ask ceo to arbitrate.
```

Watch them work with `/crew-agents` (or the Agent Flow band): a live tree of which agent is running, with which tools and for how long.

Two kinds of parallelism, and you can use both at once:

| | Parallel **agents** | Parallel **sessions** |
|---|---|---|
| What runs | Several specialists answering one question | Several Claude Code sessions, one per batch |
| Good for | Decisions: priorities, design, tech, copy | Writing code on separate tasks |
| Isolation | They only advise | One git worktree per batch, and a hook that blocks overlapping writes |

<br>

## 👥 Who it's for

| Use it if | Skip it if |
|---|---|
| You run **more than one Claude Code session** on the same repo, one per workstream. | You work alone with **one session on a small script**: this is overhead you do not need yet. |
| You want tasks, decisions and test checklists to live in the repo as files you can **diff and review**. | You want a **hosted task board** with a UI: crew-mates is local-first and files-only. |
| You want a new session to **start knowing what is in progress**, without pasting context. | You never use git: worktrees and claims need it. |

<br>

## 🚀 Quick start

**1. Install the plugin** (in Claude Code):

```text
/plugin marketplace add Nakken13/crew-mates
/plugin install crew-mates@crew-mates
```

Restart Claude Code if the `/crew-*` commands do not appear.

**2. Set up your project** (once per project, from the project folder):

```text
/crew-init
```

It creates the `crew/` folder, detects your stack, fills every `<placeholder>` with real repo info and fails loudly until none is left.

**3. Plan and start your first tasks:**

```text
/crew-new-task Two tasks. 1) Show the cart items as a numbered list in frontend/checkout/cart.html. 2) Retry failed card charges with backoff in backend/payments/retry.py. Don't start them.
```

Commit the plan (`git add -A && git commit -m "Plan the two tasks"`), then run `/crew-start` in two terminals. Each session takes a different batch and works in its own worktree.

> [!TIP]
> Prefer not to type the install commands? Paste this into Claude Code: *"Install the crew-mates plugin (marketplace add Nakken13/crew-mates, then install crew-mates@crew-mates), then run /crew-init here."*

<details>
<summary><b>Other ways to install, and what the two names mean</b></summary>

<br>

**Manual clone ("Option C", no plugin system).** The marketplace install above is Option A and the paste-a-prompt tip is Option B. Skills, agents and Python hooks are copied straight into the project. The 12 in-process mods need the plugin (above).

```bash
git clone https://github.com/Nakken13/crew-mates.git
cp -r crew-mates/{CLAUDE.md,AGENTS.md,PRODUCT.md,CONTRIBUTING.md,SECURITY.md,crew,.claude} your-project/
```

Open `your-project` in Claude Code and run `/crew-init`.

**Try a local clone without installing:**

```bash
claude --plugin-dir /path/to/crew-mates     # one-off session, no install
```

**Why `crew-mates@crew-mates`?** The first is the plugin, the second the marketplace that serves it (`name` in `.claude-plugin/marketplace.json`). A plugin can only be installed through a marketplace.

</details>

### 👀 See it run

Two Claude Code sessions in the same repo. Session A plans two tasks and starts one batch; session B starts the other batch, in a different zone.

<!-- TODO: add the new recording as media/demo-flow.png, then uncomment:
<p align="center"><img src="./media/demo-flow.png" alt="Two terminals side by side. Session A plans two tasks with /crew-new-task, then starts the checkout batch with /crew-start. Session B starts the payments batch. A final git worktree list shows main, crew/batch-a and crew/batch-b." width="890"></p>
-->

| # | You do | What happens |
|---|---|---|
| 1 | `/crew-init` | `crew/` is created, your stack is detected, placeholders are filled. |
| 2 | `/crew-new-task …` | One task file per item, with `- [ ]` actions, filed in a batch with its **zone** (`crew/CLAUDE_BATCH.md`). A single task is written inline; the `manager` persona steps in for a multi-task breakdown or an unclear zone. |
| 3 | `git commit` | The plan is committed, so worktrees (created from `main`) contain it. |
| 4 | `/crew-start` (terminal 1) | Picks a free batch, opens `../repo-batch-a` on branch `crew/batch-a`, locks its zone. |
| 5 | `/crew-start` (terminal 2) | Picks the other batch, opens a second worktree. The two sessions never share a working tree. |
| 6 | *(a session writes into the other's zone)* | The write is refused before it runs (`exit 2`). |
| 7 | `/crew-close-task` | Checks the boxes, reviews the diff, logs the work in `HISTORY.md`, writes the test checklists. |

<br>

## ⚙️ How it works

### 1. A task is a file, its folder is its state

<p align="center"><img src="./media/task-lifecycle.png" alt="Task lifecycle: PROBLEMS to TODO to CURRENT_TASKS, with PAUSED and ICEBOX on the side, then HISTORY.md and TESTS/IA + TESTS/DEV when done. /crew-start moves a task into progress and /crew-close-task finishes it." width="900"></p>

There is no status field to forget to update: moving the file (`git mv`) *is* the state change. A file is never in two folders at once, and `git log --follow` on a task file is its whole history.

### 2. Batching keeps parallel sessions apart

<p align="center"><img src="./media/parallel-sessions.png" alt="Two Claude Code sessions each work in their own worktree and zone. A PreToolUse hook rejects a write from session B into session A's zone before it runs." width="900"></p>

Plenty of scaffolds give you a prompt template and a folder layout. crew-mates tracks *which files each task touches* (its **zone**), groups tasks that share a zone into the same batch, and **prevents** a collision when a batch overlaps an active one it does not belong to. Two layers:

- **Layer 1 – physical isolation.** Each active batch runs in its own `git worktree` (`../<repo>-batch-<slug>/`) on its own branch (`crew/batch-<slug>`). Two sessions on two batches never point at the same working tree.
- **Layer 2 – a blocking gate.** A `PreToolUse` hook intercepts every `Edit`/`Write`/`MultiEdit` and every mutating `Bash` command (`rm`, `mv`, `cp`, redirections, `git mv`) and **rejects it (`exit 2`) before it runs** if the path falls under a `Zone:` locked by a *different* session. The lock is registered the moment a task moves `TODO → CURRENT_TASKS`, under a mutex with an atomic replace, so two sessions racing for the same batch cannot both win.

```text
🟢 Batch A — Zone: frontend/checkout/**   [worktree ../repo-batch-a/, branch crew/batch-a]
🟢 Batch B — Zone: backend/payments/**    [worktree ../repo-batch-b/, branch crew/batch-b]
🔴 Batch C — Zone: frontend/checkout/**   <-- overlaps Batch A, write blocked (exit 2) before it happens
```

<details>
<summary><b>Details: hooks, cost, and session digest</b></summary>

<br>

- The `PreToolUse` hook only spawns Python when it can matter: a shell pre-filter skips it unless `crew/CLAUDE_CONTEXT/.gate_armed` exists (present only while 2 or more sessions hold locks) or the `Bash` call is a claim. Solo sessions pay about 24 ms instead of 159 ms per `Edit` (medians of 20 runs on Windows 11, [results](./docs/v2/e2e-results.md#3-figures)). `CREW_HOOK_PROFILE=minimal` disables the gate.
- A `SessionStart` hook (`startup|resume|clear|compact`) injects a read-only digest of up to 2000 characters: active and paused tasks with `n/m` checkboxes, active batches, other sessions' locks and the last 3 `HISTORY.md` entries. `CREW_SESSION_DIGEST=off` disables it.
- A `Stop` hook regenerates `INDEX.md` / `BATCH_LOCKS.md` and re-checks zone overlaps every turn, as a retroactive fallback.

</details>

### 3. What is in the box

<p align="center"><img src="./media/how-it-works.png" alt="You type slash commands. Inside Claude Code, the crew-mates plugin adds 10 skills, 7 personas, Python hooks and 12 zero-token mods. Skills create, move and close tasks in your repo; hooks block and lock writes; mods read the repo to draw status bands." width="900"></p>

| Piece | What it does |
|---|---|
| 🗂️ `crew/` | The task folders: `PROBLEMS`, `TODO`, `CURRENT_TASKS`, `PAUSED`, `ICEBOX`, `TESTS`, `CLAUDE_CONTEXT`. |
| 🌳 Per-batch `git worktree` | Physical isolation: each active batch gets its own checkout and branch. |
| ⚡ 10 `/crew-*` skills | Drive the whole lifecycle deterministically (see [Commands](#-commands)). |
| 🎭 8 agents in `agents/` | Specialist subagents for decisions (`ceo`, `manager`, `architect`, `designer`, `comms`, `social`, `seo`) that Claude can consult in parallel, plus a read-only `reviewer` used by `/crew-close-task`. |
| 🎨 `ux-intuitive` skill | The designer's UX decision system, preloaded into the `designer` agent: color roles, button system, purposeful motion, error prevention, expert patterns and emotional design, so end users never have to think. |
| 🧩 `component-libraries` skill | Lets the designer pick real components from six free libraries and look at them in a sandbox before recommending, with rules against generic "AI slop". |
| 🪝 `crew_hook.py` | One file, three hooks: the `PreToolUse` gate, the `SessionStart` digest, the `Stop` sync. |
| 🪝 `spec_to_task_hook.py` | Runs asynchronously on file writes, keeping specs and tasks in sync. |
| 🧰 `crew_tools.py` + `crewlib/` | On-demand local tools: usage, planner, checkpoints, index, `doctor`. |
| 🎛️ `hooks/register.ts` + `hooks/mods/*` | The 12 zero-token UI mods. |
| 📖 `CLAUDE.md` / `AGENTS.md` | Skill routing and context-efficiency rules, wired into Claude Code from day one. |

Everything is plain Markdown, JSON state and dependency-free code: readable, greppable, diffable in a normal PR review. Only the usage history is not: it sits in a local SQLite file that Git ignores.

<br>

## ⌨️ Commands

### Everyday commands

| Command | What it does | Use it when | Example |
|---|---|---|---|
| `/crew-init` | Creates the `crew/` scaffold and project docs (`CLAUDE.md`, `AGENTS.md`, `PRODUCT.md`, `SECURITY.md`, `CONTRIBUTING.md`), detects your stack and checks that no `<placeholder>` is left. | Once per project. | `/crew-init` |
| `/crew-new-task` | Turns a request into task files with concrete `- [ ]` actions (plus `## Acceptance` and `Verification:` when the task comes from a spec), files them in a batch with their `Zone:`, then runs `crew_hook.py lint` on the result. | You have work to plan. | `/crew-new-task Add retry with backoff in backend/payments/retry.py` |
| `/crew-start` | Picks the next collision-free task (`crew_hook.py next-task`), opens its batch in a dedicated worktree. Resumes unfinished work first. | You start or resume a session. | `/crew-start` |
| `/crew-close-task` | Closes a finished task: review passes sized to the diff (quick, standard or deep), a second pass limited to the corrections when a serious problem was found, entry in `HISTORY.md`, test checklists in `crew/TESTS/{IA,DEV}/`, local commit of `crew/`. | The code is done. | `/crew-close-task` |
| `/crew-status` | Read-only health report: active batches, zone overlaps, locks, orphaned tasks or worktrees. | You wonder what is going on, or why a write was refused. | `/crew-status` |
| `/crew-count` | Counts how many batches can run in parallel right now, with ready-to-use terminal titles. | You decide how many sessions to open. | `/crew-count` |
| `/crew-dashboard` | Starts the optional local web dashboard (default `http://127.0.0.1:8943`). | You prefer clicking to typing. | `/crew-dashboard` |
| `/crew-collab` | Team-mode switch (solo by default): asks your name, turns on remote claims, sets aside tasks other devs own, shows who has what. `on` / `off` / `status` / `sync`. | Several people share the repo. | `/crew-collab on` |
| `/crew-update` | Pulls engine-file updates into an already set-up project without touching `crew/` task data. | You updated the plugin. | `/crew-update` |
| `/crew-version` | Prints the installed crew-mates version. | You report a bug. | `/crew-version` |

### Which command should I use?

| Situation | Run |
|---|---|
| New project, first time | `/crew-init` |
| I have a feature or bug to plan | `/crew-new-task` |
| I am ready to code, or coming back to a session | `/crew-start` |
| I just finished a task | `/crew-close-task` |
| I am not sure what is happening, or a write was blocked | `/crew-status` |
| How many terminals can I open in parallel? | `/crew-count` |
| A teammate uses crew-mates too | `/crew-collab on` |
| I updated the plugin | `/crew-update` |

### Instant UI commands (0 LLM tokens)

These are handled in-process by the mods, so they cost nothing and answer immediately.

| Command | What it shows |
|---|---|
| `/crew-ui` | Overview of all 12 mods and their ON/OFF state. |
| `/crew-efficiency [task [NAME]\|week\|all]` | What each task used, next to its quality ([details](#-what-crew-mates-saves-and-how-to-check-it)). |
| `/crew-ui all [on\|off]` | Opens or closes every pane and status band at once. |
| `/crew-ui radar [on\|off]` | Global counter: sessions online, current tasks, todo. |
| `/crew-ui progress [on\|off]` | Task, batch and ETA progress bars. |
| `/crew-board` (or `/crew-ui board`) | Kanban of the active batch: Todo, In Progress, Done, Blocked. |
| `/crew-turns` (or `/crew-ui turns`) | Side pane logging every turn: tokens in and out, cache read and write, tool calls, duration. |
| `/crew-stack` (or `/crew-ui stack`) | Tree of everything active in the session (`CLAUDE.md`, MCP servers, skills, personas, mods, hooks) with source and priority. |
| `/crew-agents` (or `/crew-ui agents`) | Live tree of running subagents. |
| `/crew-ui cache` | Prompt-cache countdown pane. |
| `/crew-ui weather [on\|off]` | One-line context-window gauge. |
| `/crew-ui usage [on\|off]` | Orange band with your `/usage` stats (5 h, 7 d, context, cost). |

### Chain the tasks: `/crew-auto`

Type `/crew-auto` once: each time a task is closed and merged, it waits 5 s, then runs `/clear` and `/crew-start` for you. It costs no more than typing them yourself.

- A question, a permission or a blocked task leaves you in charge; the chain goes on once the task is closed.
- Send a message, or leave a draft in the prompt box, and the chain is on hold: nothing is cleared until you type `/crew-auto` again.
- It turns itself off and says why when nothing is left to start, a closed task is not merged, a turn is interrupted or fails, or the 5-hour limit is used at 90 %.
- `/crew-auto off` stops it, `/crew-auto status` says where it is. It is off until typed, and again after a restart of Claude Code.

### Specialist agents

See [A crew of specialists](#-a-crew-of-specialists) for the 7 agents and how to run them in parallel.

<br>

## 📏 What crew-mates saves, and how to check it

A session sends its whole context again with every request, so long sessions, and sessions that rediscover what the last one knew, cost more. Four parts work on that, all on your machine. With a [manual clone](#-quick-start), nothing is saved before a compaction and `/crew-efficiency` does not exist: ask Claude to save checkpoints, and run `python crew/crew_tools.py efficiency`.

| Part | What it does | What you do |
|---|---|---|
| **Checkpoints** | Before a compaction, saves the ticked and remaining actions, the list of changed files, and the notes Claude had already saved: decisions, failed approaches, next step. `/crew-start` hands it to the next session, marked `fresh`, or `stale` when the code moved since. | Before a `/clear` in the middle of a task, ask Claude to save a checkpoint with its notes. |
| **Knowledge** | One Markdown file per finding in `crew/KNOWLEDGE/` (root cause, rule, failed approach…), with the version of the files it comes from. At most 3 are offered when a task starts; one whose files changed is marked `stale`. | Review the files like any others: they are in Git. |
| **Risk levels** | Each change gets a level, R0 to R4, that sets how deep the review at closure goes (table below). | Nothing. A `Risk: R3` line in a task raises its level; nothing lowers it. |
| **`/crew-efficiency`** | Tokens, context size, active time and reviews of each task, next to its quality, then at most three things worth doing. No model call. | Type it when you want to check. |

| Risk | Typical change | Review |
|---|---|---|
| R0, R1 | Documentation; small and isolated code | quick |
| R2 | Normal feature | standard |
| R3 | Permissions, tokens, locks, price rounding, your own `Risky zones:`; any large change | standard, on your session's model; deep for a large change |
| R4 | Sensitive paths (auth, payments, migrations…), destructive SQL | deep |

A task with a `Profile:` line (`backend`, `docs`…) also gets criteria to prove, more of them as the risk goes up. A failed one stops the closure at any level; at R4, one that is not proved stops it too. Only you can decide to close anyway, and your reason goes into the history.

**No token saving is proved yet**, so none is announced here. A comparison needs at least 8 closed tasks on each side, on the same model; the last results have 17 tasks after the change and none before ([results and samples](./docs/v2/e2e-results.md#3-figures)).

### One task, from start to closure

The answers below come from a real run on a throwaway project, shortened. Claude reads them; you see its summary.

**1. `/crew-start`** takes `retry-card-charges`, opens `../shop-batch-payments`, and estimates the risk from the zone:

```json
{"action": "start", "branch": "crew/batch-payments",
 "route": {"risk": "R4", "model": "inherit", "effort": "high", "why": ["…", "sensitive path: backend/payments/"]}}
```

**2. The session stops half way**, after a checkpoint. The next `/crew-start` gets it back:

```json
{"freshness": "fresh", "next_action": ["Test the third failure"],
 "remaining": ["Retry with backoff", "Test it"],
 "failed_approaches": ["Retrying a refused card: the bank blocks it"],
 "files": ["backend/payments/retry.py"]}
```

Had the file changed in between, it would say `"freshness": "stale", "reason": "files changed since"`, and Claude would read the code first.

**3. `/crew-close-task`** finds 14 changed lines, yet asks for a deep review, because they handle payments. The task has `Profile: backend`, so at R4, 9 criteria need a proof:

```json
{"risk": "R4", "size": "deep", "code_lines": 14,
 "evidence": {"missing": ["tests-pass", "input-errors", "…", "failure", "rollback"], "blocking": true}}
```

Each one is proved by a line under `## Evidence` in the task, such as ``- tests-pass: PASS — `python -m pytest`, 12 passed``. `blocking` then becomes `false`.

**4. What was learned stays**, in `crew/KNOWLEDGE/2026-12-30-do-not-retry-a-refused-card-38720b88.md`, for the next task on these files.

**5. `/crew-efficiency`** shows what it took. Two tasks of this repository, on 2026-12-30:

```text
Efficiency · last 7 days, 9 tasks, 10 sessions

Task                  Model        Req   Ctx Input Output CacheR CacheW Active Agt Rev Tools Valid  1st Reop Regr
fix-start-without-git opus-5-6      51  178k   108    74k   5.1M   216k   ≈37m   3   3  231k early  ~no    0    0
fix-guard-without-cr… opus-5-6      55  123k   124    46k   5.4M   182k   ≈17m   2   2  226k early  ~no    0    0
…
Worth doing (+1 in the JSON output):
1. sessions above 150k tokens: 7 of 10 (81% of all input, 334 requests) [measured]
   → Use /clear or a new session between two tasks.
```

`~` is a rule of thumb, `≈` an estimate, `-` unavailable, the rest is measured. `early` means closed less than 14 days ago: too soon to call it validated. `/crew-efficiency` also takes `week`, `all` or `task <name>`.

### Limits

- **Your session's model is never switched.** The prompt cache belongs to one model, so a switch would send the whole context again. The model and effort are advice; only subagents, such as the reviewer, are started with them.
- **No conversion into quota or money.** The report counts tokens by class. How they weigh on your 5-hour or 7-day limit is not known.
- **Suggested files can miss some.** They did not beat a plain search for the words of the title by the margin set beforehand (50 commits, [figures](./docs/v2/context-recall.md)), so `/crew-start` does not show them. `crew_tools.py context <task>` still lists them on request.
- **Long test outputs are not shortened.** Tests, builds and linters were 3.2% of the tool output here (931 calls), then 6.3% (1533 calls, [results](./docs/v2/e2e-results.md#3-figures)), under the 10% set to build it ([decision](./docs/v2/spikes/output-digest-decision.md)).
- **No warning while Claude goes round in circles.** `crew_tools.py loops` counts it afterwards.
- **One repository measured**, this one. Figures come from Claude Code's transcripts, whose format is not documented: if it changes, the report says "unavailable" rather than guess.

`crew_tools.py` comes with the plugin: ask Claude to run it, or see [Troubleshooting](#-troubleshooting) for the full path. `telemetry : off` stops the usage figures ([Configuration](#-configuration)); checkpoints, knowledge and risk levels have no switch. For what is stored and how to delete it, see [`SECURITY.md`](./SECURITY.md#what-is-stored-on-your-machine).

<br>

## 🎛️ Zero-Token Mods

crew-mates ships **12 native TypeScript mods** loaded in-process. They draw live status bands above your prompt and interactive side panes **without spending a single LLM token**. They need a Claude Code build that supports hook `modules` (validated on `v2.1.314`; check with `claude plugin validate .`).

```text
┌─ AbovePrompt (live 0-token status bands) ─────────────────────────────────────────────┐
│ 🟢 2 Sessions online | ⚡ 2 Current Tasks | 📋 3 Todo | Crew 2                       │
│ Task : [████░░] 4/6 (66%)  │  Batch : [██████░░] 3/4 tasks (75%)  │  ⏱️ ETA: ~8 min (~45k tokens left) │
│ 🎭 Agent Flow (1 active / 2 total)                                                    │
│   ├── ✅ architect [Read, Glob, Grep] · 8s                                            │
│   └── 🔄 manager [Read, Glob, Grep, Write, Edit] · 12s                                │
│ ☀️ Clear [██░░░░░░] 42k/200k (21%)                                                    │
│ 🔥 Cache (5 min) 04:18 | cache_read: 140k · cache_creation: 8k (hit 94%)              │
└───────────────────────────────────────────────────────────────────────────────────────┘
> _
```

If another session holds a lock on a file you try to edit, or your prompt cache drops below 60 s, an alert shows above the prompt:

```text
🚨 ZONE COLLISION: `backend/payments/stripe.ts` (Edit) falls under the Zone `backend/payments/` locked by @9f5944ac (Batch B)!
⚠️ CACHE EXPIRE <60s (5 min) 00:42 | cache_read: 140k · cache_creation: 8k (hit 94%)
```

<details>
<summary><b>The 12 mods, one by one</b></summary>

<br>

**Visibility and context (1–5)**

| # | Mod (`hooks/mods/`) | Surface | What it does (100% local) |
|---|---|---|---|
| 1 | `prompt-cache-control.ts` | Pane (`/crew-ui cache`) + toast | Shows the prompt-cache TTL and expiry reported by Claude Code as a live countdown (estimated and marked `~` on versions that do not report them), the likely cause of the last miss, read/write token counters, hit rate and a `< 60s` expiry warning. |
| 2 | `token-weather.ts` | Band + toast | Context gauge, emoji + digits (`☀️ 13%  20k/150k`): ☀️ <50%, ⛅ 50–74%, ⛈️ 75–89%, 🚨 ≥90%. Hidden until a turn reports the real size, and again right after `/clear`. |
| 3 | `turn-inspector.ts` | Pane (`/crew-turns`) | Per-turn log: tokens, cache, deduplicated tool calls, duration, context bar. |
| 4 | `stack-viewer.ts` | Pane (`/crew-stack`) | Tree of everything active in the session, annotated with source and priority (`P1` local override to `P3` plugin or docs). |
| 5 | `agent-flow.ts` | Pane (`/crew-agents`) + band | Live execution tree of subagents and personas (running, done, blocked, failed, tools, elapsed time). |

**Tasks, batches and multi-session (6–10, 12)**

| # | Mod (`hooks/mods/`) | Surface | What it does (100% local) |
|---|---|---|---|
| 6 | `crew-radar.ts` | Band | `🟢X ⚡Y 📋Z ⏸️W` (sessions, running, todo, paused), worktree-aware. Hidden until the first count; refreshed right after a tool that touches `crew/` and every 5 s between turns (moves by other sessions). |
| 7 | `batch-progress.ts` | Band | Task and batch progress bars from the checkboxes of the active task and `CLAUDE_BATCH.md`; updates mid-turn. |
| 8 | `batch-dependency-graph.ts` | Pane (`/crew-board`) | Kanban and dependency board; flags `PAUSED/` tasks, prerequisites and cross-session zone blocks. |
| 9 | `file-lock-monitor.ts` | Band + toast | Instant red banner if the file you edit is held by another session or falls in a zone it locked. |
| 10 | `batch-eta-cost.ts` | Band | Learns task duration (active time, idle time left out) and token velocity per batch to show `⏱️ ETA: ~8 min (~45k tokens left)`. |
| 11 | `usage-band.ts` | Band | Orange `/usage` stats (5h and 7d limits, context, cost) on the right of the band, read from `$.session.usage()`. |
| 12 | `crew-count-band.ts` | Band | Red `Crew x/n` right after the crew radar: x = batches running (paused ones excluded), n = most you can run in parallel with the current zones (running + launchable, same count as `/crew-count`, via the plugin's own `crew_hook.py`). n moves when a batch finishes and frees its zone. Hidden while unknown or if the count fails. In collab mode only your tasks count (other devs' TODO and remote claims left out). Recounted right after a tool that touches `crew/`, and between turns when the crew state changes on disk. |

**Golden rules.** (1) **0 extra tokens**: no `$.model.complete`, no prompt injection, no LLM tool registration; everything relies on local telemetry, `crew/` files and `$.ui`. One exception, off until you type it: `/crew-auto` runs `/clear` and `/crew-start` in your session. (2) **No dependencies**: pure TypeScript on Claude Code's sandboxed `$` API, no `node_modules`, no bundler. (3) **One entrypoint**: `hooks/register.ts` multiplexes lifecycle events across the 12 modules in `hooks/mods/`.

**Layout of `hooks/`**

```text
hooks/
├── hooks.json                 # Declares "modules": ["./register.ts"] + Python PreToolUse/Stop/Session* hooks
├── register.ts                # Single mod entrypoint and the unified /crew-ui command
├── mods.test.ts               # Test suite run by `claude plugin test .`
└── mods/
    ├── shared.ts              # Sandbox-safe types, Markdown/batch/lock parsers, worktree and zone matchers
    └── <one file per mod>     # The 12 mods above
```

</details>

<details>
<summary><b>What's new (1.3.2 → 1.3.10)</b></summary>

<br>

- **`Crew N` band (1.3.2):** a red segment showing how many sessions you can launch in parallel, next to the crew radar. It only runs the script shipped with the plugin, never one from the repo you have open.
- **Orange `/usage` band:** your 5h / 7d limits, context and cost on the right of the band.
- **Narrow terminals (1.3.6, 1.3.8):** the band now adapts to the terminal width. It goes on two rows when it does not fit, and `Crew N` no longer gets squeezed out.
- **Load fix (1.3.4):** a `$.plugin?.root` call made Claude Code refuse the whole mods module. Fixed.
- **Non-blocking count (1.3.3):** `Crew N` no longer delays the band while it counts.
- **`Crew ?` (1.3.5, 1.3.7):** shown when the count fails, without error detail.
- **Position and first render (1.3.9, 1.3.10):** `Crew N` sits right after the radar, before the weather, and shows up at session start instead of after a resize.
- **`Crew x/n` (1.3.12):** the segment now shows running batches over the parallel maximum, e.g. `Crew 2/5`.
- **`Crew x/n` ignores paused batches (1.3.13):** only batches with a task in `CURRENT_TASKS` count as running.

Full details in the [CHANGELOG](./CHANGELOG.md).

</details>

**Bands do not show up?** Run `claude plugin validate .`: the output must include `hooks/hooks.json names a hooks module`. If not, your Claude Code build predates hook modules; update it. Without mod support the skills, personas and Python hooks still work.

<br>

## 📊 Optional: local web dashboard

A read/write web UI over your `crew/` folders (tasks, batches, tests). Local only (`127.0.0.1`), optional.

- **From Claude Code:** run `/crew-dashboard`.
- **Standalone on Windows:** double-click `crew/dashboard.bat` (copied into every project by `/crew-init`). It finds the server in `%CREW_DASHBOARD_DIR%`, then `scripts/dashboard/` in the repo, then the newest installed plugin under `%USERPROFILE%\.claude\plugins\cache\crew-mates\`.

The first run creates an isolated venv (`.dashboard-venv/`) and installs the dashboard requirements. Python 3 must be on the `PATH`. Open the URL printed in the terminal (default `http://127.0.0.1:8943`; a free port is picked if it is taken). `Ctrl+C` stops the server.

<br>

## 👥 Optional: several devs on one repo

By default a project is **solo**: nothing is shared beyond git, so two devs can start the same task before either pushes. Run **`/crew-collab on`** to change that.

| Command | Effect |
|---|---|
| `/crew-collab on` | Asks your name (the owner of your claims), turns team mode on, and sets aside the `TODO` tasks that belong to somebody else (an `Owner:` line in the task file or a published claim). Tasks with no owner stay "unassigned" and are never started by `/crew-start`. |
| `/crew-collab status` | Shows who has how many tasks. |
| `/crew-collab sync` | Run after a pull: fetches the claims (`git pull` does not), sets aside the new tasks of other devs, refreshes the counts. A task with no known owner stays yours. |
| `/crew-collab off` | Goes back to solo. |

Under the hood it sets `remote_claims : true` in `crew/CLAUDE_CONTEXT/CREW_CONFIG.md` (off by default; each dev opts in). `/crew-start`, `/crew-new-task` and `/crew-close-task` then share "who is on what" and the `TODO` tasks through a dedicated git ref, `refs/crew/claims`, pushed on its own (never on `main`). A claim is an atomic compare-and-swap, so two devs cannot take the same task or two overlapping zones, and the dashboard shows a read-only team Kanban. It costs zero tokens: a script does the work, not Claude.

**Limits:** only devs who opted in are protected; semantic duplicates (different title and zone) rely on Claude reading the title list; a crashed session's claim expires after 8 h; push rights on the remote are required; it does not prevent code merge conflicts. Details in `crew/CLAUDE_CONTEXT/AGENTS.md`.

<br>

## 📋 Requirements

| | |
|---|---|
| **Claude Code** | A build that supports plugins. For the in-UI mods, also `hooks/hooks.json` `modules` (check with `claude plugin validate .`). |
| **Python** | 3.11+ (CI runs 3.11 and 3.13). Standard library only for the hooks; the optional dashboard needs `scripts/dashboard/requirements.txt`. |
| **git** | Required (worktrees, claims). |
| **OS** | Linux and Windows are covered by CI; macOS is expected to work but is not tested. |

<br>

## 🔧 Configuration

All optional. Environment variables:

| Variable | Values | Effect |
|---|---|---|
| `CLAUDE_CACHE_TTL` | `5m` \| `1h` | Prompt-cache TTL to assume when Claude Code does not report it (default `1h`). |
| `CREW_HOOK_PROFILE` | `minimal` | Skips the `PreToolUse` gate (`Stop` and `SessionEnd` keep syncing indexes and locks). |
| `CREW_SESSION_DIGEST` | `off` | Disables the read-only `SessionStart` digest. |
| `CREW_DASHBOARD_DIR` | `<path>` | Overrides where `crew/dashboard.bat` looks for `scripts/dashboard/server.py`. |

Project settings, one `key : value` line each in `crew/CLAUDE_CONTEXT/CREW_CONFIG.md`. A missing line means the default, in bold:

| Setting | Values | Effect |
|---|---|---|
| `review_floor` | **`quick`** \| `standard` \| `deep` | Minimum depth of the review at closure. It only adds checks: a risky change keeps its deeper review. The same line in a task file wins for that task. |
| `telemetry` | **`on`** \| `off` | Usage figures, kept on your machine. `off` stops collecting them, and `/crew-efficiency` says so. |
| `context_manifest` | **`auto`** \| `off` | Suggested files at the start of a task. No effect in this version, even if `doctor` shows it as active: the feature was [not kept](./docs/v2/context-recall.md). |
| `output_digest` | **`auto`** \| `off` | Shortened test and build outputs. No effect in this version: the feature was [not built](./docs/v2/spikes/output-digest-decision.md). |

<br>

## 🔄 Updating

**Plugin install.** From a regular terminal (outside Claude Code):

```bash
claude plugin marketplace update crew-mates
claude plugin update crew-mates@crew-mates
```

Then restart Claude Code and run `/crew-update` in each project. `/crew-update` pulls engine-file changes into a set-up project and **never touches your task data** (`crew/TODO`, `CURRENT_TASKS`, `PAUSED`, `PROBLEMS`, `ICEBOX`, `TESTS`, `HISTORY.md`). Every engine file gets one of four statuses before anything is written:

| Status | Meaning |
|---|---|
| `up_to_date` | Nothing to do. |
| `new` | Added upstream, missing locally: created. |
| `apply` | Unchanged locally since the last update: safe to refresh. |
| `conflict` | You edited it, or it is one of your documents (`CLAUDE.md`, `AGENTS.md`, `PRODUCT.md`…): shown as a diff, never overwritten without your say-so. |

> [!NOTE]
> Updates are detected by the `version` field of `.claude-plugin/plugin.json`. If it was not bumped, the command answers "already at the latest version" even though new commits exist. The in-session `/plugin update crew-mates` may only open the plugin list; the terminal commands are the reliable way.

**Manual clone.** Run `git pull` in your clone, then `/crew-update` in each project (it also refreshes `crew_hook.py`, `spec_to_task_hook.py` and the local `.claude/skills/crew-*` and `.claude/agents/*` copies).

<details>
<summary><b>English file names (older projects)</b></summary>

<br>

Early versions used French names. They are all still **read**, so nothing breaks, but new projects get `HISTORY.md`, `HISTORY_ARCHIVE.md`, `TASK_CHANGELOG.md`, `LIFECYCLE.md`, a `## Unsorted` section in `CLAUDE_BATCH.md`, and `Level:` / `Risky zones:` in `TESTS_POLICY.md`. To move an existing project over (optional, per project):

```bash
# plugin install: use ${CLAUDE_PLUGIN_ROOT}/scripts/crew_update.py instead of crew/crew_update.py
python crew/crew_update.py --project . --migrate-names           # dry run: lists renames, rewrites, conflicts
python crew/crew_update.py --project . --migrate-names --apply   # uses `git mv`; never overwrites
```

| Former (French) | Now |
|---|---|
| `HISTORIQUE.md`, `HISTORIQUE_ARCHIVE.md` | `HISTORY.md`, `HISTORY_ARCHIVE.md` |
| `CHANGELOG_TACHES.md` | `TASK_CHANGELOG.md` |
| `CYCLE_DE_VIE.md` | `LIFECYCLE.md` |
| `## À classer` | `## Unsorted` |
| `Niveau :` / `Zones risquées :` | `Level:` / `Risky zones:` |

Do it only once **every collaborator** has updated the plugin: an older version does not know the English names and would recreate the French files next to yours.

</details>

<details>
<summary><b>Migrating from <code>claude-crew</code> (before 1.0.0)</b></summary>

<br>

The plugin was renamed `crew-mates` (the `claude-` prefix is reserved). Every `/crew-*` command is unchanged. (The GitHub repo was renamed `crew-mates` later, in 1.7.1.) Once per machine:

```text
/plugin uninstall claude-crew
/plugin marketplace remove claude-crew
/plugin marketplace add Nakken13/crew-mates
/plugin install crew-mates@crew-mates
```

Then run `/crew-update` in each project. **Your project files are safe:** the `/plugin` commands only touch the plugin cache, `/crew-update` never writes your data, your documents (`PRODUCT.md`, `CLAUDE.md`, `AGENTS.md`…) are never overwritten, and customized engine files are reported as `conflict` and never overwritten without your confirmation. Read the dry-run plan before confirming, keep your version for every `conflict`, and answer **no** if asked to "seed" the baseline on a project whose files you edited by hand.

</details>

<br>

## 🩺 Troubleshooting

| Symptom | Fix |
|---|---|
| The `/crew-*` commands do not appear. | Restart Claude Code after installing. Check with `claude plugin list`. |
| No status bands or panes. | Run `claude plugin validate .` and look for `hooks/hooks.json names a hooks module`. If it is missing, update Claude Code. |
| A write was refused with `exit 2`. | Another session holds a lock on that zone. Run `/crew-status` to see who, finish or pause that batch, or pick another one with `/crew-start`. `CREW_HOOK_PROFILE=minimal` turns the gate off. |
| A feature seems inactive, or `/crew-efficiency` says "unavailable". | Ask Claude to run `crew_tools.py doctor`, or run it yourself (below). It shows the versions, Python, Git, the local store, the settings in effect and why a feature is off. It changes nothing. |
| `plugin update` says "already at the latest version". | The `version` in `.claude-plugin/plugin.json` was not bumped; see [Updating](#-updating). |
| The dashboard does not start on Windows. | Python 3 must be on the `PATH` (`py` or `python`), and the plugin must be installed for `crew/dashboard.bat` to find the server. |
| `/crew-init` stops on a placeholder. | That is intended: it fails loudly until every `<placeholder>` is filled (`check_placeholders.py`). |

To run a `crew_tools.py` command from a terminal, go to the project folder. With the plugin, in Bash or PowerShell, replace `<version>` with yours, given by `/crew-version`:

```bash
python "$HOME/.claude/plugins/cache/crew-mates/crew-mates/<version>/scripts/crew_tools.py" doctor
```

**Up to version 1.11.0**, most commands work on the plugin's own folder unless you name your project: put `CLAUDE_PROJECT_DIR="$PWD"` in front of the command in Bash, or run `$env:CLAUDE_PROJECT_DIR = "$PWD"` before it in PowerShell (it then stays set until you close the terminal).

With a manual clone, `python crew/crew_tools.py doctor` is enough. The answer is JSON; the `report` field of `doctor` holds the same content as text.

<br>

## ❓ FAQ

**How do I stop two Claude Code sessions from editing the same file?**
Run each batch in its own worktree and let the gate do its job: when a task moves from `TODO` to `CURRENT_TASKS`, the session locks the batch's `Zone:`, and the `PreToolUse` hook refuses writes from another session that touch it. See [How it works](#-how-it-works).

**How do I keep task state between Claude Code sessions?**
A task is a Markdown file and its state is the folder it is in. Finished work goes to `crew/CLAUDE_CONTEXT/HISTORY.md`, and a `SessionStart` hook injects a digest of what is in progress.

**Does it need a server or a database?**
No server, and no database to install. The hooks are stdlib-only Python scripts, the task state is Markdown and JSON in your repo, and usage history goes to a local SQLite file (`crew/.local/crew.db`, ignored by Git) that you can delete. The web dashboard is optional and listens on `127.0.0.1` only.

**Does it send my code anywhere?**
No. The hooks and mods only work with local files and session telemetry, and the mods make no model call of their own; `/crew-auto`, off until you type it, starts the next task in your session as if you had typed `/crew-start`. The one network action is optional team mode, which pushes a git ref to your own remote.

**Can I use it with a tool other than Claude Code?**
No, it is built on Claude Code hooks, skills and plugins.

<br>

## 📚 Docs

| Doc | What it covers |
|---|---|
| [`CLAUDE.md`](./CLAUDE.md) | The project rules and skill routing, and the `/crew-init` step by step. |
| [`AGENTS.md`](./AGENTS.md) | Guide for agents working in this repo. |
| [`crew/CLAUDE_CONTEXT/LIFECYCLE.md`](./template/crew/CLAUDE_CONTEXT/LIFECYCLE.md) | Task lifecycle and batching rules in full (template copy). |
| [`CHANGELOG.md`](./CHANGELOG.md) | What changed in every version. |
| [`CONTRIBUTING.md`](./CONTRIBUTING.md) | Dev setup and how to send a PR. |
| [`SECURITY.md`](./SECURITY.md) | How to report a vulnerability, what is stored on your machine and how to delete it. |
| [`docs/v2/e2e-results.md`](./docs/v2/e2e-results.md) | What was tested and measured, with the size of each sample. |
| [`CODE_OF_CONDUCT.md`](./CODE_OF_CONDUCT.md) | Community rules. |

<br>

## 🧪 Testing and verification

If you are developing or auditing crew-mates:

```bash
claude plugin test .                         # the 12 zero-token mods, in Claude Code's mod harness
claude plugin validate .                     # audits mod hooks, commands and sandboxed $-API calls (0 LLM calls)
pytest -q                                    # Python hooks, updater and dashboard
python scripts/dev/verify_plugin_package.py  # manifests, hooks.json, mod inventory, script sync
python scripts/dev/sync_engine.py            # regenerate packaged copies (scripts/, skills/, agents/); --check reports drift
```

The diagrams in [`media/`](./media) are Excalidraw scenes (`*.excalidraw`): open them on [excalidraw.com](https://excalidraw.com) to edit, then export the PNG.

<br>

## 🤝 Contributing

Issues and PRs welcome, see [`CONTRIBUTING.md`](./CONTRIBUTING.md). If crew-mates saves you a merge conflict, a ⭐ helps other people find it.

[![GitHub stars](https://img.shields.io/github/stars/Nakken13/crew-mates?style=social)](https://github.com/Nakken13/crew-mates)

## 📄 License

MIT, see [`LICENSE`](./LICENSE).
