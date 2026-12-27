#!/usr/bin/env python3
"""Give every Claude Code, Codex and OpenCode session of this user the shared skills.

  agentops user-skills status              what is linked now
  agentops user-skills install --dry-run   what would change
  agentops user-skills install             link the skills; safe to repeat
  agentops user-skills remove              the way back: take the links away

Each skill is one link into this checkout, so an update of the checkout updates the
skill everywhere. Nothing is set up per repository. A file, folder or link that
this command did not make is never replaced or removed.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Kept apart from skills/, which holds what a repository can select in its dispatch manifest.
SKILLS = ("before-asking-the-user",)
# Where each tool looks for the skills of a user. OpenCode reads all three. It has its own
# link because a sandbox may show it only ~/.config/opencode.
PLACES = {"Claude Code": ".claude/skills", "Codex": ".agents/skills", "OpenCode": ".config/opencode/skills"}


def state(link: Path, target: Path) -> str:
    if link.is_symlink():
        return "linked" if Path(os.readlink(link)) == target else "other"
    return "other" if link.exists() else "missing"


def main(argv: list[str] | None = None, *, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(prog="agentops user-skills", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("status", "install", "remove"))
    parser.add_argument("--dry-run", action="store_true", help="say what would change, change nothing")
    parser.add_argument("--home", type=Path, default=Path.home(), help="another home folder, for a trial")
    args = parser.parse_args(argv)

    if args.command == "install" and not (root / ".git").is_dir():
        print(f"user-skills: {root} is not a main checkout, and links into it would break when it is removed. "
              "Run this from the main checkout.", file=sys.stderr)
        return 2
    rows = [(tool, args.home.absolute() / place / name, root / "user-skills" / name)
            for name in SKILLS for tool, place in PLACES.items()]
    found = [state(link, target) for _, link, target in rows]
    missing = sorted({str(target) for _, _, target in rows if not (target / "SKILL.md").is_file()})
    if args.command == "install" and (missing or "other" in found):
        for path in missing:
            print(f"user-skills: {path} has no SKILL.md", file=sys.stderr)
        for (_, link, _), now in zip(rows, found):
            if now == "other":
                print(f"user-skills: {link} exists and is not from here; move it away first", file=sys.stderr)
        print("Nothing was changed.", file=sys.stderr)
        return 2

    acts = {"install": "missing", "remove": "linked"}.get(args.command)
    would = "would " if args.dry_run else ""
    for (tool, link, target), now in zip(rows, found):
        if now != acts:
            note = {"linked": "linked", "missing": "not linked", "other": "something else is there, left alone"}[now]
            print(f"{tool}: {link}: {note}")
            continue
        if not args.dry_run:
            if args.command == "install":
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(target)
            else:
                link.unlink()
        print(f"{tool}: {would}link {link} -> {target}" if args.command == "install" else f"{tool}: {would}remove {link}")
    return 1 if args.command == "status" and set(found) != {"linked"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
