# Contributing to crew-mates

Community-maintained project, light on process. If you're opening a PR:

## Branches

No naming convention enforced; `feat/<slug>`/`fix/<slug>` if you want a default.

## Commits

Conventional Commits preferred (`feat:`, `fix:`, `docs:`, `refactor:`, ...)
but not required — a clear message explaining the *why* is enough.

## Pull requests

Open against `main`. Keep the diff scoped to one change; explain what
problem it solves and how you tested it. CI (`.github/workflows/ci.yml`) runs the
Python tests on Linux and Windows, the package verifier, the mirror check and the
mod tests; it must be green.

## Local setup

```bash
python -m pip install pytest -r scripts/dashboard/requirements.txt -r scripts/dashboard/requirements-dev.txt
python -m pytest crew scripts -q
python scripts/dev/verify_plugin_package.py
```

The mod tests (`hooks/mods.test.ts`) import `claude-code/testing`, which only
exists inside Claude Code; to run them with bun, copy `hooks/` somewhere and
replace that import with `bun:test` (see the `mods` job in the CI workflow).

## Packaged mirrors are generated

Some files exist twice: the copy this repo dogfoods (`crew/`, `.claude/`) and the
copy the plugin ships (`scripts/`, `skills/`, `agents/`). **Edit the dogfood copy
only**, then run `python scripts/dev/sync_engine.py`. `--check` exits 1 on drift,
and `python scripts/dev/verify_plugin_package.py` fails on it too.

## Add an engine module

One file per concern in `crew/crewlib/`, standard library only. A module with a
`cli(argv)` function that returns a dict becomes a command, with nothing to register:

```python
# crew/crewlib/hello.py
"""Say hello.

Command: `hello [name]`.
"""


def cli(argv):
    return {"ok": True, "report": f"Hello {argv[0] if argv else 'you'}"}
```

```bash
python crew/crew_tools.py hello crew   # {"ok": true, "report": "Hello crew"}
```

Then write its tests in `crew/test_crewlib_<name>.py` and run `sync_engine.py`; the
package checks and `/crew-update` find the module on their own. Rules:

- `{"ok": false, "error": "..."}` gives exit code 1. An optional feature that cannot
  work says so with a reason; it never blocks a start or a closure.
- Data goes through `crewlib/store.py`: declare your tables and their retention
  there. Store counts, names and hashes, never the text of a prompt, a command or
  an output, and update the table in [`SECURITY.md`](./SECURITY.md).
- `crew_hook.py` imports a module only when it needs it, and must work without it.

## Benchmark

```bash
python scripts/dev/bench/run.py --compare docs/v2/baseline/bench.json
```

Offline: no model call, no network. It exits 1 when a result gets worse, or when a
size or a time grows by more than 10% (times are only compared on the same kind of
machine). CI does not run it: run it when you change `crewlib`. To add a scorer, see
[`scripts/dev/bench/README.md`](./scripts/dev/bench/README.md).

## Versioning the scaffold

The scaffold's version lives in the `version` field of
[`.claude-plugin/plugin.json`](./.claude-plugin/plugin.json) — the single
source of truth, not a separate `VERSION` file. Bump convention (semver):

- **patch** — hook/skill fix, no structural change.
- **minor** — new skill, agent, or rule added.
- **major** — breaking structural change to `crew/` or `CLAUDE.md`.

Every bump gets an entry in [`CHANGELOG.md`](./CHANGELOG.md). Projects
already bootstrapped via `/crew-init` pick up engine-file changes with
`/crew-update` (see [`README.md`](./README.md)) — it never touches your
`crew/` task data and never silently overwrites a file you've personalized.
