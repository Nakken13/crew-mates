# -*- coding: utf-8 -*-
"""Crew engine modules, one per concern (docs/v2/V2_TARGET_ARCHITECTURE.md, D1).

Standard library only. A module with a top-level `def cli(argv) -> dict` is a command
of `crew_tools.py`; one without it is shared code. No list to edit: the mirrors
(`scripts/crewlib/`) and the files shipped by `/crew-update` are derived by glob.
"""
import os

# Windows looks for `git` in the current folder first: never run one that came with the project.
_GUARD = "NODEFAULTCURRENTDIRECTORYINEXEPATH"  # Windows ignores the case
# As the user set it, in their spelling: outside Windows each one is a variable of its own. crew_hook.py sets another one,
# so whoever needs `user_environ` loads this package first (crew_tools.py does).
_GIVEN = {k: v for k, v in os.environ.items() if k.upper() == _GUARD}
GUARD_ADDED = not _GIVEN
os.environ.setdefault(_GUARD, "1")


def user_environ():
    """Environment for a command of the user: a script of the current folder may be started by its name there."""
    return {**{k: v for k, v in os.environ.items() if k.upper() != _GUARD}, **_GIVEN}


def _hook():
    # Lazy: crew_hook.py may itself import a module of this package (running as a script, it
    # must first register itself as sys.modules["crew_hook"], else it is executed twice).
    import crew_hook
    return crew_hook


def project_root():
    """Project root of this session (the worktree's, in a worktree), resolved by the hook."""
    return _hook().ROOT


def main_root():
    """Root of the main checkout, shared by every worktree (locks, local store)."""
    return _hook().MAIN_ROOT


def has_project():
    """Whether there is a crew project here. A worktree may have no crew/ (ignored by Git): the main checkout tells.
    Same rule as `crew_hook.has_project`."""
    return (main_root() / "crew" / "CLAUDE_CONTEXT").is_dir()
