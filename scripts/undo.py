#!/usr/bin/env python3
"""Clear away the hooks of the former `agentops undo`: `agentops undo switch off`.

`agentops undo` saved the files before and after each agent turn. It was withdrawn on
29 December 2026: in its first days about 350 turns were saved and none was taken back,
while its hook ran at almost every tool call. Git and separate worktrees cover the need;
Claude Code has /rewind for its own edits. Only the way out is left here. The hook entries
it left in the settings do nothing.

  agentops undo switch off         take the hook entries out, after showing them and asking (--dry-run)
"""
from __future__ import annotations

import argparse
import sys

from turn_undo import switch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentops undo", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("switch", help="take the old hook entries out of the settings")
    p.add_argument("action", choices=("off",))
    p.add_argument("--tool", choices=tuple(switch.TOOLS), help="only this one")
    p.add_argument("--dry-run", action="store_true", help="only show what would change")
    p.set_defaults(checkout=None)
    return switch.run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
