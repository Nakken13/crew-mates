# -*- coding: utf-8 -*-
"""Crew engine modules, one per concern (docs/v2/V2_TARGET_ARCHITECTURE.md, D1).

Standard library only. A module with a top-level `def cli(argv) -> dict` is a command
of `crew_tools.py`; one without it is shared code. No list to edit: the mirrors
(`scripts/crewlib/`) and the files shipped by `/crew-update` are derived by glob.
"""
import os

# Windows looks for `git` in the current folder first: never run one that came with the project.
_GUARD = "NODEFAULTCURRENTDIRECTORYINEXEPATH"  # Windows ignores the case
GUARD_ADDED = _GUARD not in os.environ
os.environ.setdefault(_GUARD, "1")


def user_environ():
    """Environment for a command of the user: a script of the current folder may be started by its name there."""
    # Whatever the case: crew_hook.py spells it otherwise, which makes a second variable outside Windows.
    return {k: v for k, v in os.environ.items() if not (GUARD_ADDED and k.upper() == _GUARD)}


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
    """Whether there is a crew project here. A worktree may have no crew/ (ignored by Git): the main checkout tells."""
    return (main_root() / "crew" / "CLAUDE_CONTEXT").is_dir()
