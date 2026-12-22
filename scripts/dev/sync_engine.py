#!/usr/bin/env python3
"""Regenerate the packaged mirrors of the dogfood files.

Source of truth (edit these)         ->  generated mirror (never edit by hand)
  crew/crew_hook.py                      scripts/crew_hook.py
  crew/spec_to_task_hook.py              scripts/spec_to_task_hook.py
  crew/crew_update.py                    scripts/crew_update.py
  crew/crew_tools.py                     scripts/crew_tools.py
  crew/crewlib/**                        scripts/crewlib/**
  .claude/skills/<name>/SKILL.md         skills/<name>/SKILL.md  (pairs listed in verify_plugin_package)
  .claude/skills/<name>/references/**    skills/<name>/references/**
  .claude/agents/*.md                    agents/*.md

Usage:
  python scripts/dev/sync_engine.py            # rewrite drifted mirrors
  python scripts/dev/sync_engine.py --check    # exit 1 if any mirror drifted (CI / pre-commit)
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_plugin_package as vpp  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]

def _norm(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def sync(repo: Path = REPO_ROOT, check: bool = False) -> list[str]:
    """Bring mirrors in line with their sources. Returns the paths that drifted
    (and, unless `check`, were rewritten). Line endings of an existing mirror are
    preserved, so a CRLF checkout is never reported as drift."""
    changed = []
    for src_rel, rel in vpp.mirror_pairs(repo):
        src = repo / src_rel
        if not src.exists():  # verify_plugin_package reports a missing source
            continue
        expected = _norm(src.read_bytes())
        dst = repo / rel
        current = dst.read_bytes() if dst.exists() else None
        if current is not None and _norm(current) == expected:
            continue
        changed.append(rel)
        if not check:
            crlf = current is not None and b"\r\n" in current
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(expected.replace(b"\n", b"\r\n") if crlf else expected)
    for rel in vpp.orphan_mirrors(repo):
        changed.append(rel)
        if not check:
            (repo / rel).unlink()
    return changed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="report drift, change nothing, exit 1 if any")
    args = ap.parse_args(argv)
    changed = sync(REPO_ROOT, check=args.check)
    verb = "DRIFT" if args.check else "synced"
    for rel in changed:
        print(f"{verb}: {rel}")
    if not changed:
        print("mirrors up to date")
    return 1 if (changed and args.check) else 0


if __name__ == "__main__":
    sys.exit(main())
