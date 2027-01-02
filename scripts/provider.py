#!/usr/bin/env python3
"""Say which AI provider is out of usage and which one to use instead."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import tempfile

# Harness names, with the branch of the model-routing.json aliases that lists their models.
PROVIDERS = {"claude": "anthropic", "codex": "codex", "kimi": None, "opencode": None}

EPILOG = """\
Examples:
  agentops provider                                 # who is out now, and what to use
  agentops provider out codex                       # use Claude until you say Codex is back
  agentops provider out codex --until 2027-01-09    # back by itself on that day
  agentops provider out claude --use codex --until 3d
  agentops provider back codex

This is a note on this machine, in $XDG_STATE_HOME/agentops/providers.json. Sessions read it
before they delegate, and `agentops dispatch run` refuses a worker that is out. It changes no
file in a repository. Exit status: 0, or 2 for a usage error or an unreadable note."""


def path() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agentops" / "providers.json"


def out_now(now: dt.datetime | None = None) -> dict[str, dict]:
    """Providers that are out, as name -> {use, until}. An entry whose time has passed is not out."""
    now = now or dt.datetime.now().astimezone()
    try:
        entries = json.loads(path().read_text(encoding="utf-8"))
        return {name: {"use": entry["use"], "until": entry["until"]} for name, entry in entries.items()
                if entry["until"] is None or dt.datetime.fromisoformat(entry["until"]) > now}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"cannot read {path()}: {exc}") from None


def instead(name: str, out: dict[str, dict]) -> str | None:
    """The provider to use for name, or None when every one it leads to is out."""
    seen = set()
    while name in out and name not in seen:
        seen.add(name)
        name = out[name]["use"]
    return None if name in out else name


def describe(name: str, out: dict[str, dict]) -> str:
    until = out[name]["until"]
    when = f"until {dt.datetime.fromisoformat(until):%Y-%m-%d %H:%M}" if until else f"until `agentops provider back {name}`"
    use = instead(name, out)
    if use is None:
        return f"{name} is out of usage {when}, and so is its replacement. Ask the operator which to use."
    branch = PROVIDERS.get(use)
    models = f" Take models from the `{branch}` branch of the aliases in model-routing.json." if branch else ""
    return f"{name} is out of usage {when}. Use {use}.{models}"


def moment(text: str) -> dt.datetime:
    now = dt.datetime.now().astimezone()
    try:
        if span := re.fullmatch(r"(\d{1,3})([dh])", text):
            value = now + dt.timedelta(**{"days" if span[2] == "d" else "hours": int(span[1])})
        else:
            value = dt.datetime.fromisoformat(text).astimezone()
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a date, a date with a time, or a span such as 3d or 12h") from None
    if value <= now:
        raise argparse.ArgumentTypeError(f"{text} has already passed")
    return value


def save(entries: dict[str, dict]) -> None:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".providers-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(entries, file, indent=2)
            file.write("\n")
        os.replace(temporary, target)
    except BaseException:
        os.unlink(temporary)
        raise


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agentops provider", description=__doc__, epilog=EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = p.add_subparsers(dest="command")
    out = commands.add_parser("out", help="mark a provider as out of usage")
    out.add_argument("name", choices=PROVIDERS)
    out.add_argument("--use", choices=PROVIDERS, help="what to use instead (default: claude, or codex when claude is out)")
    out.add_argument("--until", type=moment, metavar="WHEN",
                     help="when it is usable again: 2027-01-09, 2027-01-09T14:00, 3d or 12h (default: until you say so)")
    back = commands.add_parser("back", help="mark a provider as usable again")
    back.add_argument("name", choices=PROVIDERS)
    return p


def main(argv: list[str] | None = None) -> int:
    p = parser()
    args = p.parse_args(argv)
    try:
        out = out_now()
    except ValueError as exc:
        print(f"agentops provider: {exc}", file=sys.stderr)
        return 2
    if args.command == "out":
        use = args.use or ("codex" if args.name == "claude" else "claude")
        if use == args.name:
            p.error(f"{use} cannot replace itself")
        out[args.name] = {"use": use, "until": args.until.isoformat(timespec="seconds") if args.until else None}
        if instead(args.name, out) is None:
            p.error(f"{use} is out of usage too; name another with --use")
        save(out)
    elif args.command == "back":
        out.pop(args.name, None)
        save(out)
    print("\n".join(describe(name, out) for name in out) or "No provider is marked as out of usage.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
