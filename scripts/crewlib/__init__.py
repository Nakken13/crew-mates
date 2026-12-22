# -*- coding: utf-8 -*-
"""Crew engine modules, one per concern (docs/v2/V2_TARGET_ARCHITECTURE.md, D1).

Standard library only. A module with a top-level `def cli(argv) -> dict` is a command
of `crew_tools.py`; one without it is shared code. No list to edit: the mirrors
(`scripts/crewlib/`) and the files shipped by `/crew-update` are derived by glob.
"""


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
