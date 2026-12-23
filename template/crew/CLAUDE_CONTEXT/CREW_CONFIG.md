# Project crew configuration

File owned by the project: `/crew-update` never modifies it. Lines
`key : value`, freely editable.

## Remote claims (several devs on the same repo)

Syncs in near real time "who is working on what" and the `TODO/` tasks
created, via the git ref `refs/crew/claims` (pushed on its own, never on `main`).
Enable it when several people run `/crew-start` on the same repo;
each one must enable it to be protected. Details: `crew/CLAUDE_CONTEXT/AGENTS.md`.

remote_claims : false

Git remote used for the ref (default: `origin`): a name listed by `git remote`, not an address:

claims_remote : origin

Ref carrying the claims (default: `refs/crew/claims`). If your git server refuses
custom refs, uncomment to fall back to a dedicated branch:

# claims_ref : refs/heads/crew-claims

## Optional features

A missing line means the default, shown here. A task can override a value with
the same line in its own file. An unknown value is ignored,
except for `telemetry`, which it turns off.

Minimum review depth at closure (`quick`, `standard`, `deep`). It can only add
checks: a change the engine judges risky keeps its deeper review:

review_floor : quick

Shorten long test and build outputs (`auto`, `off`):

output_digest : auto

Suggest the files a task probably needs when it starts (`auto`, `off`):

context_manifest : auto

Usage figures, kept on this machine in `crew/.local/` (`on`, `off`):

telemetry : on

Some of these features arrive in later versions. To see which are active here,
and why one is not, ask Claude to run the engine's `crew_tools.py doctor`.
