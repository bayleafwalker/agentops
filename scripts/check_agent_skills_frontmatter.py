#!/usr/bin/env python3
"""Fail when an agent definition preloads skills through ``skills:`` frontmatter.

No observer sees a preloaded skill, so ``instructions.skill_coverage`` in a session
binding can only call that path harmless while nothing uses it
(docs/plans/2026-10-10-native-skill-observation-coverage.md, section 2.5). This lint
keeps it unused. It never records a skill from frontmatter: that would be a compiled
profile, which TS-3 rejects.

With no arguments it checks this repository's ``.claude/agents``,
``/projects/dev/.claude/agents`` and ``~/.claude/agents``; a directory that does not
exist has nothing to preload. Exits 1 and names the file and line for each violation, or
for an agent file that cannot be read.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

GUARD_NAME = "lint:no-agent-skills-frontmatter"
SKILLS_KEY = re.compile(r"""^\s*(?:\{.*)?["']?skills["']?\s*:""")


def default_directories() -> list[Path]:
    return [Path(__file__).resolve().parents[1] / ".claude" / "agents",
            Path("/projects/dev/.claude/agents"),
            Path.home() / ".claude" / "agents"]


def violations(directories: list[Path]) -> list[str]:
    found = []
    for directory in directories:
        try:
            files = sorted(directory.rglob("*.md")) if directory.is_dir() else []
        except OSError as exc:
            found.append(f"{directory}: unreadable: {exc}")
            continue
        for path in files:
            try:
                lines = path.read_text(encoding="utf-8-sig").splitlines()
            except (OSError, UnicodeDecodeError) as exc:
                found.append(f"{path}: unreadable: {exc}")
                continue
            if not lines or lines[0].strip() != "---":
                continue
            for number, line in enumerate(lines[1:], start=2):
                if line.strip() == "---":
                    break
                if SKILLS_KEY.match(line):
                    found.append(f"{path}:{number}: preloads skills, which no observer records")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directories", nargs="*", type=Path,
                        help="agent directories to check instead of the default three")
    args = parser.parse_args(argv)
    found = violations(args.directories or default_directories())
    for line in found:
        print(line, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
