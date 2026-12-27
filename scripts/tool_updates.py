#!/usr/bin/env python3
"""Bring this user's ``uv tool`` installations up to their published releases: ``status``, ``check`` or ``go``.

``go`` needs a terminal, refuses an agent's session and asks once. A wheel is installed only
from a local copy that matches the checksum recorded on its release (uv does not check a
checksum in the address for a local file, so this script does). Both wheels, the new one and
the one to go back to, are kept in the state directory. Only installed tools named in TOOLS
are touched; everything else is named and left alone.

``check`` ends with 0 when they are current, 10 when one is behind and 1 when it cannot tell.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path

from operator_todo.screen import agent_session, is_terminal

# distribution: (repository, release tag before the version, command that must start)
TOOLS = {
    "actionq": ("bayleafwalker/actionq", "v", "actionctl"),
    "auditctl": ("bayleafwalker/auditctl", "auditctl-v", "auditctl"),
    "kctl": ("bayleafwalker/kctl", "kctl-v", "kctl"),
    "sprintctl": ("bayleafwalker/sprintctl", "v", "sprintctl"),
}
NOT_DONE = 10


class Stop(Exception):
    """Why one tool, or the whole run, cannot go on."""


def run(*cmd, env=None, cwd=None, check=True, timeout=900) -> subprocess.CompletedProcess:
    try:
        done = subprocess.run([str(part) for part in cmd], env=env, cwd=cwd, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=timeout)
    except OSError as exc:
        raise Stop(f"cannot run {cmd[0]}: {exc.strerror}") from None
    except subprocess.TimeoutExpired:
        raise Stop(f"{cmd[0]} gave no answer within {timeout} seconds") from None
    if check and done.returncode:
        raise Stop(f"`{' '.join(str(part) for part in cmd[:4])}` failed:\n{(done.stderr or done.stdout)[-800:]}")
    return done


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "agentops" / "tool-updates"


# --- what is installed -------------------------------------------------------

@dataclass
class Installed:
    name: str
    home: Path
    version: str | None
    python: str | None
    extras: list[str]
    commands: dict[str, Path]
    odd: str = ""  # why this installation is not replaced

    def site(self) -> Path | None:
        return next(self.home.glob("lib/python*/site-packages"), None)


def uv_dirs() -> tuple[Path, Path]:
    return (Path(run("uv", "tool", "dir").stdout.strip()),
            Path(run("uv", "tool", "dir", "--bin").stdout.strip()))


def installed(name: str, tools: Path) -> Installed | None:
    home = tools / name
    if not home.is_dir():
        return None
    found = Installed(name, home, None, None, [], {})
    meta = next(home.glob(f"lib/python*/site-packages/{name}-*.dist-info/METADATA"), None)
    if meta:
        line = re.search(r"^Version: (\S+)", meta.read_text(errors="replace"), re.M)
        found.version = line.group(1) if line else None
    with contextlib.suppress(OSError):
        python = re.search(r"^version_info = (\d+\.\d+)", (home / "pyvenv.cfg").read_text(), re.M)
        found.python = python.group(1) if python else None
    try:
        tool = tomllib.loads((home / "uv-receipt.toml").read_text())["tool"]
        requirements = tool["requirements"]
        found.extras = sorted(requirements[0].get("extras", []))
        found.commands = {entry["name"]: Path(entry["install-path"]) for entry in tool["entrypoints"]}
    except (OSError, KeyError, IndexError, TypeError, ValueError):
        found.odd = "its uv receipt cannot be read"
        return found
    if len(requirements) != 1 or requirements[0].get("name") != name:
        found.odd = "it was installed with further packages, which a reinstall would drop"
    elif requirements[0].get("editable"):
        found.odd = "it is an editable install of a checkout"
    return found


# --- what is released --------------------------------------------------------

@dataclass
class Release:
    name: str
    version: str
    tag: str
    page: str
    wheel: str
    sha256: str


def gh_json(*args: str):
    try:
        return json.loads(run("gh", *args, timeout=60).stdout)
    except ValueError:
        raise Stop("gh gave an answer that is not JSON") from None


def latest_version(name: str) -> str:
    repo, prefix, _ = TOOLS[name]
    listed = gh_json("release", "list", "--repo", repo, "--limit", "200", "--json", "tagName,isDraft,isPrerelease")
    pattern = re.compile(re.escape(prefix) + r"(\d+\.\d+\.\d+)")
    versions = [match.group(1) for item in listed
                if not item["isDraft"] and not item["isPrerelease"] and (match := pattern.fullmatch(item["tagName"]))]
    if not versions:
        raise Stop(f"{repo} has no published release")
    return max(versions, key=version_key)


def release(name: str, version: str) -> Release:
    repo, prefix, _ = TOOLS[name]
    tag = prefix + version
    found = gh_json("release", "view", tag, "--repo", repo, "--json", "assets,name,body,url,isDraft")
    wheel = f"{name}-{version}-py3-none-any.whl"
    assets = [asset for asset in found["assets"] if asset["name"] == wheel]
    if found["isDraft"] or len(assets) != 1:
        raise Stop(f"release {tag} is a draft or has no {wheel}")
    # The forge's digest of the asset, and what the release's own title and notes say.
    recorded = set(re.findall(r"sha256:\s*`?([0-9a-f]{64})\b",
                              f"{assets[0].get('digest') or ''}\n{found.get('name')}\n{found.get('body')}"))
    if len(recorded) != 1:
        raise Stop(f"release {tag} records {'no' if not recorded else 'more than one'} sha256 for its wheel")
    return Release(name, version, tag, found.get("url") or f"https://github.com/{repo}/releases/tag/{tag}",
                   wheel, recorded.pop())


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fetch(item: Release) -> Path:
    """The verified local copy of a release's wheel."""
    kept = state_dir() / "wheels" / item.sha256[:16] / item.wheel
    if kept.is_file() and digest(kept) == item.sha256:
        return kept
    kept.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=kept.parent) as into:
        run("gh", "release", "download", item.tag, "--repo", TOOLS[item.name][0], "--pattern", item.wheel,
            "--dir", into)
        got = Path(into) / item.wheel
        if not got.is_file() or digest(got) != item.sha256:
            raise Stop(f"the downloaded {item.wheel} does not match the recorded sha256 {item.sha256}; "
                       "not installing")
        got.replace(kept)
    return kept


def differences(found: Installed, wheel: Path) -> list[str]:
    """Files of the installation that are not the wheel's files."""
    site = found.site()
    if site is None:
        return ["no installed files"]
    with zipfile.ZipFile(wheel) as zipped:
        inside = {name: hashlib.sha256(zipped.read(name)).hexdigest() for name in zipped.namelist()
                  if not name.endswith("/") and ".dist-info/" not in name and ".data/" not in name}
    have = {path.relative_to(site).as_posix(): digest(path)
            for top in {name.split("/")[0] for name in inside}
            for path in ([site / top] if (site / top).is_file() else (site / top).rglob("*"))
            if path.is_file() and "__pycache__" not in path.parts}
    return sorted(name for name in inside.keys() | have.keys() if inside.get(name) != have.get(name))


# --- installing --------------------------------------------------------------

def spec(name: str, extras: list[str], wheel: Path) -> str:
    wanted = f"[{','.join(extras)}]" if extras else ""
    return f"{name}{wanted} @ {wheel.as_uri()}"


def install_command(name: str, extras: list[str], python: str | None, wheel: Path) -> list[str]:
    version = ["--python", python] if python else []
    return ["uv", "tool", "install", "--force", *version, spec(name, extras, wheel)]


def starts(name: str, commands: Path, home: Path, version: str) -> str:
    """Run the tool; say what showed that it is the new version."""
    command = commands / TOOLS[name][2]
    with tempfile.TemporaryDirectory() as empty:
        said = run(command, "--version", cwd=empty, check=False, timeout=60)
        if not said.returncode:
            if version not in said.stdout.split() and version not in re.findall(r"[\d.]+\d", said.stdout):
                raise Stop(f"`{command.name} --version` says {said.stdout.strip()!r}, not {version}")
            return f"`{command.name} --version` says {version}"
        run(command, "--help", cwd=empty, timeout=60)
    meta = run(home / "bin" / "python", "-I", "-c",
               f"import importlib.metadata as m; print(m.version({name!r}))", timeout=60).stdout.strip()
    if meta != version:
        raise Stop(f"the installed package says {meta}, not {version}")
    return f"`{command.name} --help` runs and the package says {version} (it has no --version)"


def rehearse(found: Installed, wheel: Path, version: str) -> None:
    """Install into a throwaway place first, so a release that cannot install replaces nothing."""
    with tempfile.TemporaryDirectory(prefix="tool-updates-") as place:
        env = dict(os.environ, UV_TOOL_DIR=f"{place}/tools", UV_TOOL_BIN_DIR=f"{place}/bin")
        run(*install_command(found.name, found.extras, found.python, wheel), env=env)
        starts(found.name, Path(place) / "bin", Path(place) / "tools" / found.name, version)


def users(found: Installed) -> list[str]:
    """This user's processes that run from the installation, by process ID and program name only."""
    inside = str(found.home) + os.sep
    entries = {str(path) for path in found.commands.values()}
    using = []
    for proc in Path("/proc").glob("[0-9]*"):
        if proc.name == str(os.getpid()):
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            args = os.fsdecode((proc / "cmdline").read_bytes()).split("\0")
            used = any(arg.startswith(inside) or arg in entries for arg in args)
            if not used:
                used = inside in os.fsdecode((proc / "maps").read_bytes())
            if used:
                using.append(f"{proc.name} ({(proc / 'comm').read_text().strip()})")
        except OSError:
            continue  # it ended, or is not ours to read
    return sorted(using)


def wait_for_users(found: Installed, seconds: float, poll: float) -> None:
    end = time.monotonic() + seconds
    said = None
    while using := users(found):
        if using != said:
            print(f"  {found.name} is in use by process {', '.join(using)}; waiting up to "
                  f"{seconds:g} s for it to end (Ctrl-C is safe)", flush=True)
            said = using
        if time.monotonic() >= end:
            raise Stop(f"still in use by process {', '.join(using)}; not replaced. Run this again when it has ended")
        time.sleep(poll)


def prepare_way_back(found: Installed) -> str:
    """The command that restores what is installed now, made certain before anything changes."""
    why = ""
    try:
        old = release(found.name, found.version or "")
        wheel = fetch(old)
        changed = differences(found, wheel)
        if not changed:
            return shlex.join(install_command(found.name, found.extras, found.python, wheel))
        why = f"{len(changed)} installed files differ from release {old.tag}"
    except Stop as exc:
        why = str(exc).splitlines()[0]
    copy = state_dir() / "copies" / f"{found.name}-{found.version}-{time.strftime('%Y%m%dT%H%M%S')}"
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(found.home, copy, symlinks=True)
    print(f"  {found.name}: {why}, so the installation was copied")
    return (f"rm -rf {shlex.quote(str(found.home))} && "
            f"cp -a {shlex.quote(str(copy))} {shlex.quote(str(found.home))}")


# --- the run -----------------------------------------------------------------

def pending_file(name: str) -> Path:
    """Written before a replacement and removed once it is verified, so a cut-off run is finished."""
    return state_dir() / f"pending-{name}.json"


def pending(name: str) -> dict | None:
    try:
        return json.loads(pending_file(name).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise Stop(f"{pending_file(name)} cannot be read; look at it and remove it") from None


@dataclass
class Row:
    name: str
    found: Installed | None = None
    latest: str | None = None
    unfinished: dict | None = None
    problem: str = ""

    @property
    def behind(self) -> bool:
        if not self.latest:
            return False
        if self.unfinished:
            return True
        return bool(self.found and self.found.version and version_key(self.found.version) < version_key(self.latest))

    def line(self) -> str:
        have = self.found.version or "unreadable" if self.found else "not installed"
        note = self.problem.splitlines()[0] if self.problem else ""
        if not note and self.unfinished:
            note = "an earlier update did not finish"
        elif not note and self.behind:
            note = f"BEHIND; {self.found.odd}, so it is left alone" if self.found.odd else "BEHIND"
        elif not note and self.found:
            note = "current" if self.found.version == self.latest else "left alone"
        return f"{self.name:<10} installed {have:<14} released {self.latest or '?':<8} {note}".rstrip()


def survey(tools: Path) -> list[Row]:
    rows = []
    for name in TOOLS:
        row = Row(name)
        try:
            row.unfinished = pending(name)
            row.found = installed(name, tools)
            if not row.found and not row.unfinished:
                continue
            row.latest = latest_version(name)
        except (Stop, OSError, KeyError, TypeError) as exc:
            row.problem = f"cannot tell: {exc}"
        rows.append(row)
    return rows


def show(rows: list[Row], tools: Path) -> None:
    for row in rows:
        print(row.line())
    if not rows:
        print("none of the handled tools is installed")
    others = sorted(path.name for path in tools.glob("*") if path.is_dir() and path.name[:1] != "."
                    and path.name not in TOOLS) if tools.is_dir() else []
    if others:
        print(f"not handled here: {', '.join(others)}")


def replace(row: Row, bin_dir: Path, wait: float, poll: float) -> str:
    """Replace one tool and return the way back."""
    earlier = row.unfinished
    if earlier:
        found = row.found or Installed(row.name, uv_dirs()[0] / row.name, None, None, [], {})
        found.extras, found.python, found.odd = earlier["extras"], earlier["python"], ""
    else:
        found = row.found
    target = release(row.name, row.latest)
    wheel = fetch(target)
    print(f"  {row.name}: {target.wheel} matches its recorded sha256", flush=True)
    rehearse(found, wheel, target.version)
    back = earlier["way_back"] if earlier else prepare_way_back(found)
    print(f"  way back: {back}", flush=True)
    wait_for_users(found, wait, poll)
    record = pending_file(row.name)
    record.write_text(json.dumps({"to": target.version, "extras": found.extras, "python": found.python,
                                  "way_back": back}) + "\n")
    try:
        run(*install_command(row.name, found.extras, found.python, wheel))
        after = installed(row.name, found.home.parent)
        if not after or after.version != target.version:
            raise Stop(f"installed version is {after.version if after else None}, expected {target.version}")
        if wrong := differences(after, wheel):
            raise Stop(f"{len(wrong)} installed files are not those of {target.tag}")
        print(f"  {starts(row.name, bin_dir, after.home, target.version)}")
    except Stop as exc:
        raise Stop(f"{exc}\n  way back: {back}") from None
    record.unlink()
    return back


def go(rows: list[Row], tools: Path, bin_dir: Path, wait: float, poll: float) -> int:
    show(rows, tools)
    unknown = [row for row in rows if row.problem]
    left = [row for row in rows if row.behind and not row.unfinished and row.found.odd]
    todo = [row for row in rows if row.behind and row not in left and not row.problem]
    if not todo:
        print("nothing to update" if not (unknown or left) else "nothing could be updated; see above")
        return 1 if unknown or left else 0
    print("\nwill replace (read the release notes first; a client can need a newer server):")
    for row in todo:
        repo, prefix, _ = TOOLS[row.name]
        have = row.found.version if row.found else None
        print(f"  {row.name} {have or '(unfinished)'} -> {row.latest}  "
              f"https://github.com/{repo}/releases/tag/{prefix}{row.latest}")
    if input("Update these? Type yes: ").strip() != "yes":
        raise Stop("not confirmed; nothing was changed")
    done, failed = [], []
    for row in todo:
        print(f"{row.name}:", flush=True)
        try:
            done.append((row, replace(row, bin_dir, wait, poll)))
        except (Stop, OSError, KeyError, TypeError, zipfile.BadZipFile, shutil.Error) as exc:
            failed.append(row.name)
            print(f"  not updated: {exc}")
    for row, back in done:
        print(f"updated {row.name} to {row.latest}\n  way back: {back}")
    failed += [row.name for row in unknown + left]
    if failed:
        print(f"NOT updated: {', '.join(failed)}. Running this again tries them again.")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("status", "check", "go"))
    parser.add_argument("--wait", type=float, default=300, help="seconds to wait for a tool that is in use")
    parser.add_argument("--poll", type=float, default=5, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.command == "go":
            if marker := agent_session():
                raise Stop(f"go is for the user; this session is marked as an agent's ({marker})")
            if not is_terminal():
                raise Stop("go needs a terminal")
            state_dir().mkdir(parents=True, exist_ok=True)
            held = (state_dir() / "lock").open("w")
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Stop("another run is in progress") from None
        tools, bin_dir = uv_dirs()
        rows = survey(tools)
        if args.command == "go":
            return go(rows, tools, bin_dir, args.wait, args.poll)
        show(rows, tools)
        if args.command == "status":
            return 1 if any(row.problem for row in rows) else 0
        behind = [row.name for row in rows if row.behind]
        unknown = [row.name for row in rows if row.problem]
        if behind:
            print(f"behind: {', '.join(behind)}")
            return NOT_DONE
        print(f"cannot tell: {', '.join(unknown)}" if unknown else "the handled tools are current")
        return 1 if unknown else 0
    except Stop as exc:
        print(f"tool-updates: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ntool-updates: interrupted; run it again to continue", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
