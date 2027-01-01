# Security Policy

## Reporting a vulnerability

Please **do not open a public issue** for a security problem. Use GitHub's
private reporting instead: *Security → Report a vulnerability* on this
repository. Include the plugin version (`/crew-version`), your OS, and the
smallest reproduction you can.

You can expect an acknowledgement within a few days. This is a small
community-maintained project: fixes are best-effort, and we credit reporters
who want it.

## Supported versions

Only the latest release on `main` receives fixes.

## What crew-mates does on your machine

Knowing this helps you judge a report (and the plugin itself):

- **Hooks run locally** (`PreToolUse`, `Stop`, `SessionStart`, `SessionEnd`,
  `PostToolUse`, `PreCompact`) as Python scripts from the plugin directory. They read and
  write files under your project's `crew/` folder and run `git` commands
  (`git mv`, `git worktree`, the closure auto-commit). They never send data
  anywhere.
- **No network access by default.** The only network traffic is the optional
  team mode (`/crew-collab on` / `remote_claims : true`), which pushes a
  dedicated ref, `refs/crew/claims`, to your own git remote with your own
  credentials. It never pushes `main` or your code.
- **Nothing is reported to anyone: no accounts, no hosted service.** Usage is
  measured on your machine and stays there; see the next section.
- **The optional dashboard** (`/crew-dashboard`) is a local web server bound to
  `127.0.0.1`; it has no authentication, so do not expose its port.
- **TypeScript mods** run in Claude Code's sandboxed mod runtime and only use
  the declared `$` API (file reads/writes, env reads, UI). They make no LLM
  call of their own. `/crew-auto`, off until typed, runs `/clear` and
  `/crew-start` in your session, which starts normal turns.

## What is stored on your machine

Everything below is in `crew/.local/`, in the main checkout. The folder holds its
own `.gitignore`, so it never reaches Git.

| What | Contents | Age limit |
|---|---|---|
| Usage figures (`crew.db`) | Read from the Claude Code transcripts of this project: token counts, output sizes, times, tool, model, agent and known command names, effort, Claude Code version, session ids, salted hashes | 180 days, except the list of transcripts read (session ids, sizes) and the salt: none |
| Task events (`crew.db`) | Which session started, paused or closed which task, and when | none |
| Advice given (`crew.db`) | Task, risk, model and effort advised | 180 days |
| Repository index (`crew.db`), once built | Names of functions and classes, their parameters and line numbers, imports, ids of past commits and the paths they changed | 180 days |
| Heavy runs (`crew.db`), only with `heavy run` | Name, duration, exit status, fingerprints of the command and of the files | 180 days |
| `checkpoints/` | The last 3 per task. Copied from the task file: title, actions, `Verification:` command, `## Evidence` lines. Also branch, commit, folder, names and fingerprints of the changed files, ids of the knowledge entries, notes written by Claude | 14 days after the closure |

Checkpoints past their limit go when another one is saved. The other limits apply only
when `store prune` runs: nothing runs it for you.

**Never copied there from a conversation:** the text of your prompts, of Claude's
answers, of commands or of their outputs. Nor the contents of your source files. Files with a
sensitive name (`.env*`, keys, secrets, credentials) are never indexed.

**One limit to know.** The task lines and notes of a checkpoint and the entries of `crew/KNOWLEDGE/` are
plain sentences. Text that looks like a secret is hidden or refused, by pattern, so an
unusual one can get through. `crew/KNOWLEDGE/` is made to be committed: review it.

Outside this folder, in `.claude/` of the project: `crew-batch-metrics.json` (durations
and tokens of closed tasks, for the time estimate) and `crew-sessions.lock` (open
sessions, their folder, their task and the files they are changing). In your home
folder, if you use `heavy run`: `~/.crew-mates/heavy.db` (which command holds the
lock). No command deletes these three; you can.

**Inspect, trim, delete.** From the project folder. These lines are for a manual clone;
with the plugin, replace `crew/crew_tools.py` with the full path given in the reference,
[Troubleshooting](./docs/reference.md#troubleshooting). Up to version 1.11.0, set
`CLAUDE_PROJECT_DIR` as shown there, or they work on the plugin's own folder:

```bash
python crew/crew_tools.py store info          # where, how big, how many rows of each kind
python crew/crew_tools.py store prune         # apply the age limits above, and 200 MB at most
python crew/crew_tools.py store purge --yes   # delete crew/.local/, checkpoints included
```

`store info` and `store purge` answer with the folder they worked on: check that it is in
your project. Deleting `crew/.local/` by hand, with no session open, does the same as
`store purge`. `crew.db` is a plain SQLite file, which any SQLite viewer opens.

**Stop measuring:** `telemetry : off` in `crew/CLAUDE_CONTEXT/CREW_CONFIG.md`. Usage
is no longer collected and advice is no longer recorded. The hook still reads the end of
the current transcript, to warn you when the context gets large; it keeps
only the size of the context at the last warning, per session. Task events,
checkpoints and heavy runs still are; what was already stored stays until you purge it.

## Hardening tips

- Review `hooks/hooks.json` and `scripts/*.py` before installing any plugin,
  this one included.
- Names entered in `/crew-collab on` are validated (`[\w .@-]{1,60}`) because
  they end up in a config line, a claim, and a shell argument.
