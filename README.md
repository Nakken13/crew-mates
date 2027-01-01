<p align="center">
  <img src="./media/crew-mates.webp" alt="Three pixel characters high-five in front of a finished app. The app's windows turn into the letters of the Crew mates logo, and the rest of the crew climbs onto it. Caption: One repo. A whole crew." width="800">
</p>

# crew-mates

A [Claude Code](https://github.com/anthropics/claude-code) plugin for running several sessions on the same repo without them overwriting each other's work.

[![Version](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2FNakken13%2Fcrew-mates%2Fmain%2F.claude-plugin%2Fplugin.json&query=%24.version&label=version&color=blue)](./CHANGELOG.md)
[![CI](https://github.com/Nakken13/crew-mates/actions/workflows/ci.yml/badge.svg)](https://github.com/Nakken13/crew-mates/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](./LICENSE)

Open two Claude Code sessions in one repo and sooner or later both edit the same file. Close them, and the next session has no idea what was half done or why.

crew-mates keeps your tasks as Markdown files in a `crew/` folder. Each session takes its own group of tasks, works in its own git worktree, and gets its writes refused if they land in files another session has locked. A new session starts with a short summary of what is in progress.

It is probably too much if you only ever run one session on a small project. It also needs git.

## Install

In Claude Code:

```text
/plugin marketplace add Nakken13/crew-mates
/plugin install crew-mates@crew-mates
```

Then, once in each project:

```text
/crew-init
```

This creates `crew/` and the project docs, and fills them in from your actual stack. If the `/crew-*` commands do not show up, restart Claude Code.

You need Python 3.11 or later and git. CI covers Linux and Windows; macOS should work but is not tested. You can also [install without the plugin system](./docs/reference.md#other-ways-to-install).

## Use

Describe the work:

```text
/crew-new-task Two tasks, don't start them.
1) Number the cart items in frontend/checkout/cart.html
2) Retry failed card charges in backend/payments/retry.py
```

You get one file per task. Commit them, so that the worktrees contain the plan, then open two terminals and run this in both:

```text
/crew-start
```

The first session takes the checkout task and the second takes the payments one, each on its own branch in its own folder. When a task is finished:

```text
/crew-close-task
```

Claude reviews the diff, writes the history entry and leaves you a list of things to test. The review goes deeper when the change is risky: payments get more scrutiny than a typo.

If you lose track, `/crew-status` shows who is doing what, and `/crew-count` tells you how many sessions you can usefully open. The other commands are in the [reference](./docs/reference.md#commands).

## How it works

<p align="center"><img src="./media/task-lifecycle.png" alt="Task lifecycle: PROBLEMS to TODO to CURRENT_TASKS, with PAUSED and ICEBOX on the side, then HISTORY.md and TESTS/IA + TESTS/DEV when done. /crew-start moves a task into progress and /crew-close-task finishes it." width="820"></p>

A task's status is the folder its file sits in. Starting a task moves the file from `TODO/` to `CURRENT_TASKS/`, and `git log --follow` on that file gives you its history.

Every task also lists the paths it will touch, its *zone*. Tasks with overlapping zones go into the same batch, and a batch belongs to one session at a time.

<p align="center"><img src="./media/parallel-sessions.png" alt="Two Claude Code sessions each work in their own worktree and zone. A PreToolUse hook rejects a write from session B into session A's zone before it runs." width="820"></p>

Worktrees do most of the separating. Behind them, a hook checks each edit and each shell command that changes files, and blocks the ones that fall in another session's zone before they run. With a single session open the check is mostly skipped, and costs about 24 ms per edit ([measured on Windows 11](./docs/v2/e2e-results.md#3-figures)).

There is no server and no account, and your code is not sent anywhere. The only network feature is team mode, which is off by default and pushes a git ref to your own remote.

## The crew

The plugin includes seven specialist agents. Claude consults them when a decision has more than one reasonable answer, or when you ask:

```text
Ask architect and designer in parallel: should we add paid plans this month?
Then ask ceo to arbitrate.
```

| Agent | Ask it about |
|---|---|
| `ceo` | Priorities, scope, whether something is worth building |
| `manager` | Splitting a request into tasks |
| `architect` | Libraries, patterns, refactoring now or later |
| `designer` | Flows, screens, choosing components |
| `comms` | Landing pages, emails, posts |
| `social` | Which platform, what format, how often |
| `seo` | Search engines, app stores, AI answers |

They give advice; none of them writes your feature. An eighth agent, `reviewer`, only works on `/crew-close-task`.

## The status line

The plugin draws a status line above your prompt, locally and without using tokens:

```text
🟢2 ⚡2 📋3 ⏸️1   Crew 2/5   T 4/6  ·  B 3/4  ·  ⏱~8min   ☀️ 21%  42k/200k
```

Two sessions open, two tasks in progress, three to do, one paused. Two batches running out of five that could. Four of six steps done on this task, about eight minutes left on the batch, and a context that is 21% full. It also warns you when you edit a file another session holds, or when the prompt cache is about to expire.

`/crew-ui` turns the parts on or off. This needs a recent Claude Code; [the reference](./docs/reference.md#zero-token-mods) says how to check yours.

## Does it save tokens?

I can't say yet. Checkpoints and saved findings are there so that a session does not have to rediscover what the last one knew, but I don't have enough comparable tasks from before and after to prove a saving. [The figures so far](./docs/v2/e2e-results.md#3-figures) are public, and `/crew-efficiency` shows what your own tasks used.

## Working with other people

By default nothing is shared beyond git. `/crew-collab on` publishes who is working on what, so two people cannot start the same task. It only protects those who turned it on. [Details and limits](./docs/reference.md#several-devs-on-one-repo).

## Updating

From a regular terminal:

```bash
claude plugin marketplace update crew-mates
claude plugin update crew-mates@crew-mates
```

Restart Claude Code, then run `/crew-update` in each project. It leaves your tasks alone, and shows you a diff instead of overwriting a file you edited.

## More

- [Reference](./docs/reference.md): every command, settings, the local dashboard, [troubleshooting](./docs/reference.md#troubleshooting)
- [Changelog](./CHANGELOG.md)
- [Security](./SECURITY.md): what is stored on your machine and how to delete it
- [Contributing](./CONTRIBUTING.md): issues and pull requests are welcome

MIT license, see [LICENSE](./LICENSE).

<!-- TODO: add the new recording as media/demo-flow.png, then show it in "Use":
<p align="center"><img src="./media/demo-flow.png" alt="Two terminals side by side. Session A plans two tasks with /crew-new-task, then starts the checkout batch with /crew-start. Session B starts the payments batch. A final git worktree list shows main, crew/batch-a and crew/batch-b." width="820"></p>
-->
