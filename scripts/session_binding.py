#!/usr/bin/env python3
"""Produce the session-scoped half of the resolved-context invariant.

``docs/contracts/session-resolved-context.md`` splits that invariant by lifetime.
The *write-scoped* half -- path attribution, resolved per write -- is instantiated by
auditctl's ``AuditContext``. The *session-scoped* half -- identity, role, harness,
environment, and the pinned revisions and digests they resolve against, resolved once
at session creation and immutable -- has had a name (``SessionBinding``) and no
producer. This is the producer.

What it is not
--------------
It is deliberately **not** ``session-capsule/v1``. Two handovers have recorded the
capsule schema as this producer's schema; reading it settles that it is not. The
capsule is *end*-of-session exhaust -- git diff, verification results, an end kind --
and it answers "what did this session do". A binding answers "what is this session,
and what entitled it", is written at the start, and never changes. Building the
capsule would have been the third instance this week of verifying the thing next to
the thing.

The question it exists to answer
--------------------------------
The contract's open finding 2 states it exactly: not "do these values agree", which a
coherent redirect already satisfies, but **"who set this, and what entitled them to"**.
So the binding records every settings source in effect by path *and content digest*.
A shared-scope process that changes what a session may do changes one of those files,
and the digest is what makes the change visible afterwards, from the record, without
re-deriving anything.

Resolution is borrowed, never re-derived
----------------------------------------
The environment record is resolved through ``resolve_environment_record`` -- the same
function ``render_environment_context`` and ``project_release`` use, hostname
normalization included. Re-deriving it here in a few lines of shell is precisely the
defect the contract exists to end: "two independent resolutions that happen to agree
are not one resolution".

Immutability is enforced, not asserted
--------------------------------------
``SessionStart`` fires again on resume, clear and compact. The first write for a
runtime session id wins; a later one is compared field by field against it. Equal, it
is a no-op and the source is recorded. Different, it is a **contradiction** and the
run fails closed with the differing fields named, per obligation 2 of the contract.
Nothing is silently preferred.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import auditctl_resolve  # noqa: E402
import check_agent_skills_frontmatter  # noqa: E402
from resolve_environment_record import (  # noqa: E402
    EnvironmentResolutionError,
    resolve_environment_record,
)

SCHEMA_VERSION = "session-binding/v0"

#: Settings layers a Claude Code session resolves against, in precedence order. Each is
#: recorded whether or not it exists: "this file was absent" is as much a part of what
#: entitled the session as its contents, and a layer that appears later is a change.
SETTINGS_LAYERS = (
    ("managed", Path("/etc/claude-code/managed-settings.json")),
    ("user", Path.home() / ".claude" / "settings.json"),
    ("project", None),  # <cwd>/.claude/settings.json
    ("local", None),  # <cwd>/.claude/settings.local.json
)


#: The load paths each harness offers. An empty ``skills`` list says "none loaded" only
#: when every one of them is observed, or unobserved with a guard that keeps it unused.
IN_USE_SKILL_PATHS = {"claude": ("skill-tool", "native-slash", "preloaded"),
                      "codex": ("codex",)}

#: The record Claude Code writes for a slash invocation. Only the command name is kept.
#: ``<command-args>`` is the user's text: it is never captured, not even in a digest.
COMMAND_RECORD = re.compile(
    r"\s*(?:<command-message>[^<]*</command-message>\s*)?"
    r"<command-name>/?([^<\s]+)</command-name>")
#: A command that shows no arguments: known elements only, holding nothing but the name.
NO_ARGUMENTS = re.compile(
    r"\s*(?:<command-message>/?(?P<shown>[^<\s]+)</command-message>\s*)?"
    r"<command-name>/?(?P<name>[^<\s]+)</command-name>\s*"
    r"(?:<skill-format>true</skill-format>\s*)?(?:<command-args>\s*</command-args>\s*)?")
#: The line the harness adds to a body that has no place for its arguments.
ARGUMENTS_LINE = re.compile(r"^ARGUMENTS:", re.M)
#: How long a transcript scan waits for the binding lock before it gives up.
SCAN_LOCK_SECONDS = 10.0
SKILL_EXPANSION_PREFIX = "Base directory for this skill:"

#: Commands the harness runs itself. They load nothing, so an expansion attached to one
#: is unexplained and leaves the scan incomplete instead of being recorded or dropped.
#: This list only decides when a command without an expansion is not a doubt.
LOCAL_COMMANDS = frozenset((
    "add-dir", "agents", "clear", "compact", "config", "context", "copy", "cost", "exit",
    "export", "fast", "feedback", "goal", "help", "hooks", "login", "logout", "mcp", "memory",
    "model", "permissions", "plugin", "quit", "reload-plugins", "rename", "resume",
    "rewind", "status", "theme", "usage", "vim",
))


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _settings_sources(cwd: Path, harness: str = "claude") -> list[dict]:
    # These are declared files, not an assertion that the harness loaded them.
    # Codex's cloud-managed/profile/CLI overrides are not observable here.
    if harness == "codex":
        codex_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
        layers = (("managed", Path("/etc/codex/config.toml")),
                  ("managed", Path("/etc/codex/requirements.toml")),
                  ("user", codex_home / "config.toml"),
                  ("user", codex_home / "hooks.json"),
                  ("project", cwd / ".codex" / "config.toml"),
                  ("project", cwd / ".codex" / "hooks.json"))
    elif harness == "claude":
        layers = SETTINGS_LAYERS
    else:
        return []  # Unobserved harness: no fabricated Claude entitlement.
    sources = []
    for scope, fixed in layers:
        if fixed is not None:
            path = fixed
        elif scope == "project":
            path = cwd / ".claude" / "settings.json"
        else:
            path = cwd / ".claude" / "settings.local.json"
        present = path.is_file()
        sources.append({
            "scope": scope,
            "path": str(path),
            "present": present,
            "sha256": _digest(path) if present else None,
        })
    return sources


def _environment(records_dir: Path, hostname: str) -> dict:
    """Resolve this host's environment record, or say plainly that it did not."""
    try:
        path = resolve_environment_record(records_dir, hostname=hostname)
    except EnvironmentResolutionError as exc:
        return {"record": None, "resolution_source": "unresolved", "detail": str(exc)}
    except OSError as exc:
        return {"record": None, "resolution_source": "unreadable", "detail": str(exc)}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"record": None, "resolution_source": "unparseable", "detail": str(exc)}
    return {
        "record": {
            "id": record.get("id"),
            "environment_class": record.get("environment_class"),
            "revision": record.get("revision"),
            "path": str(path),
            "sha256": _digest(path),
        },
        "resolution_source": "hostname-match",
        "detail": None,
    }


def _project(cwd: Path) -> dict:
    """The project binding for the workspace this session started in.

    Walks up from the session's cwd because a session routinely starts in a
    subdirectory. It records the file it found, not the directory it was launched
    from: the latter is write-scoped and belongs to `AuditContext`.
    """
    for candidate in [cwd, *cwd.parents]:
        path = candidate / "project.toml"
        if not path.is_file():
            continue
        try:
            import tomllib
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # a malformed binding is a finding, not a crash
            return {"project_id": None, "path": str(path), "sha256": _digest(path),
                    "resolution_source": "unparseable", "detail": str(exc)}
        return {
            "project_id": data.get("project_id"),
            "display_name": data.get("display_name"),
            "home_repo": data.get("home_repo"),
            "path": str(path),
            "sha256": _digest(path),
            "resolution_source": "ancestor-walk",
            "detail": None,
        }
    return {"project_id": None, "path": None, "sha256": None,
            "resolution_source": "undeclared", "detail": None}


def _native_instruction_root(cwd: Path) -> tuple[Path, str]:
    """The directory the native root-to-CWD instruction walk starts from.

    A session binding has no operator-supplied ``--root`` the way the retired
    ``instruction_doctor.py`` did, so one is derived: the directory holding
    the workspace's ``project.toml`` (the same ancestor walk ``_project``
    already does) when one is declared, else the enclosing Git worktree, else
    ``cwd`` itself -- a walk of one directory, which is still an honest
    observation and not a guess.
    """
    for candidate in [cwd, *cwd.parents]:
        if (candidate / "project.toml").is_file():
            return candidate, "project-root"
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=2, check=False,
        )
        top = result.stdout.strip()
        if result.returncode == 0 and top:
            return Path(top), "git-toplevel"
    except (OSError, subprocess.SubprocessError):
        pass
    return cwd, "cwd"


def _skill_hook_registered(cwd: Path) -> bool:
    """Whether a declared settings layer runs the Skill-tool recorder.

    Without this a host that never registered the hook would claim the path observed.
    """
    for source in _settings_sources(cwd, "claude"):
        try:
            groups = json.loads(Path(source["path"]).read_text())["hooks"]["PostToolUse"]
            for group in groups:
                matcher = group.get("matcher") or "*"
                if matcher != "*" and not re.fullmatch(matcher, "Skill"):
                    continue
                if any("session-skill.sh" in hook.get("command", "")
                       for hook in group["hooks"]):
                    return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError, re.error):
            continue
    return False


def _skill_coverage(cwd: Path, harness: str) -> list[dict]:
    """What this harness can load skills through, and which of it is observed."""
    def row(path, status, mechanism=None, qualified_by=None, guard=None):
        return {"path": path, "status": status, "mechanism": mechanism,
                "qualified_by": qualified_by, "guard": guard}

    if harness == "codex":
        return [row("codex", "unobserved")]
    if harness != "claude":
        return []
    agent_dirs = [directory / ".claude" / "agents"
                  for directory in (cwd, *cwd.parents, Path.home())]
    guarded = not check_agent_skills_frontmatter.violations(agent_dirs)
    return [
        row("skill-tool", "observed", "PostToolUse:Skill", "agentops#2481")
        if _skill_hook_registered(cwd) else row("skill-tool", "unobserved"),
        # Offering the path is not observing it: only a completed scan says "observed".
        row("native-slash", "unknown", "Stop|SubagentStop:transcript-expansion",
            "agentops#2488"),
        row("preloaded", "unobserved",
            guard=check_agent_skills_frontmatter.GUARD_NAME if guarded else None),
    ]


def _instructions(cwd: Path, harness: str = "unknown") -> dict:
    """The observed native instruction chain: root-to-CWD ``AGENTS.md``/``CLAUDE.md``.

    TS-3 (``docs/plans/2026-09-17-target-state.md``): role and skills are
    *observed*, not compiled. This is the observation half of the retired
    ``instruction_doctor.py`` (39cf66a) -- the native root-to-CWD source walk,
    recorded as path plus content digest -- and stops there. It deliberately
    does **not** port that doctor's other half: comparing the walk against a
    v2 dispatch manifest's source catalog, gates.json or a skill lock. That
    comparison is the *compiled* profile TS-3 says this estate does not keep.

    ``skills`` is empty here at ``SessionStart``: the hook fires before any skill is
    loaded in the turn, so which skills a session will use is not yet determinable at
    binding time. It is appended to afterward by ``record_skill``/``--record-skill``,
    called from a ``PostToolUse`` hook keyed on the ``Skill`` tool (#2481), and by
    ``scan_skills``/``--scan-skills`` for slash invocations (#2488). ``skill_coverage``
    says which load paths are observed; read the list through ``read_skills``, never
    alone, because an empty one usually means "not known".
    """
    root, root_source = _native_instruction_root(cwd)
    root = root.resolve()
    directories = [root]
    current = root
    try:
        relative_parts = cwd.resolve().relative_to(root).parts
    except ValueError:
        relative_parts = ()  # cwd is not under root (e.g. a one-directory walk)
    for part in relative_parts:
        current = current / part
        directories.append(current)
    sources = []
    for directory in directories:
        for name in ("AGENTS.md", "CLAUDE.md"):
            path = directory / name
            if path.is_file() and not path.is_symlink():
                sources.append({
                    "path": str(path),
                    "name": name,
                    "sha256": _digest(path),
                })
    return {
        "root": str(root),
        "root_source": root_source,
        "sources": sources,
        "skills": [],
        "skill_coverage": _skill_coverage(cwd, harness),
    }


def _resolve_skill(name: str, cwd: Path) -> dict:
    """Locate a skill's ``SKILL.md`` the way the harness would have loaded it.

    A ``plugin:skill`` name has no filesystem form here to resolve against, so it is
    left unresolved rather than guessed at. Otherwise the first existing of the cwd's
    own skills directory, the native instruction root's, and the user's is taken --
    the same three places a session's instructions are rooted in.
    """
    if ":" in name:
        return {"name": name, "path": None, "sha256": None, "resolution": "unresolved"}
    root, _ = _native_instruction_root(cwd)
    candidates = (
        (cwd.resolve() / ".claude" / "skills" / name / "SKILL.md", "cwd"),
        (root.resolve() / ".claude" / "skills" / name / "SKILL.md", "root"),
        (Path.home() / ".claude" / "skills" / name / "SKILL.md", "user"),
    )
    for path, resolution in candidates:
        if path.is_file():
            return {"name": name, "path": str(path), "sha256": _digest(path),
                     "resolution": resolution}
    return {"name": name, "path": None, "sha256": None, "resolution": "unresolved"}


def record_skill(bindings_dir: Path, session_id: str, name: str, *, cwd: Path,
                  loaded_at: str | None = None) -> dict | None:
    """Append an observed skill digest to a binding already on disk.

    Called from a ``PostToolUse`` hook on the ``Skill`` tool (#2481) -- the seam
    decided for this because the acceptance needs the digest at invocation time, and a
    ``Stop``-time reconstruction would have to parse the harness transcript instead.
    Idempotent on ``_skill_key``, so a hook that fires more than once for the same load
    is safe. Never raises -- a hook must not cost the session -- so a missing or
    unreadable binding is reported to stderr and answered with ``None``.
    """
    path = bindings_dir / f"{session_id}.json"
    entry = {**_resolve_skill(name, cwd), "loaded_at": loaded_at or _now(),
             "observed_via": "skill-tool", "loaded_sha256": None}
    try:
        with _locked_binding(path) as binding:
            _add_skill(binding.setdefault("instructions", {}), entry)
            return binding
    except Exception as exc:  # a hook must not cost the session
        print(f"session_binding: cannot record skill for session {session_id}: {exc}",
              file=sys.stderr)
        return None


@contextlib.contextmanager
def _locked_binding(path: Path, wait: float | None = None):
    """Read-modify-write one binding; it is replaced only if the block succeeds.

    With ``wait``, raises ``TimeoutError`` when the lock is not free within that many
    seconds.
    """
    # Keep the lock inode stable: unlinking it lets a third writer acquire a
    # different lock while another process is still waiting on the old one.
    # Atomic replacement alone does not protect this read-modify-write.
    with path.with_suffix(".json.lock").open("a") as lock:
        deadline = None if wait is None else time.monotonic() + wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if deadline else 0))
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("the binding lock is held") from None
                time.sleep(0.05)
        binding = json.loads(path.read_text(encoding="utf-8"))
        yield binding
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(binding, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)  # atomic: a whole binding or none


def _skill_key(entry: dict) -> tuple:
    # A slash load is identified by its place in the transcript. Its file digest is read at
    # scan time, so a skill edited between two scans must not count as another load.
    via = entry.get("observed_via", "skill-tool")
    digest = entry.get("loaded_sha256" if via == "native-slash" else "sha256")
    return via, entry.get("name"), digest, entry.get("transcript_ref")


def _shows_no_arguments(command_text: str) -> bool:
    match = NO_ARGUMENTS.fullmatch(command_text)
    return bool(match) and match["shown"] in (None, match["name"])


def _add_skill(instructions: dict, entry: dict) -> None:
    skills = instructions.setdefault("skills", [])
    if _skill_key(entry) not in map(_skill_key, skills):
        skills.append(entry)


class ScanIncomplete(Exception):
    """The transcript could not be read as a complete record of slash loads."""


def _checkpoint(transcript: Path, offset: int, prefix_sha256: str) -> dict:
    identity = hashlib.sha256(str(transcript.resolve()).encode()).hexdigest()
    marker = hashlib.sha256(f"{identity}:{offset}:{prefix_sha256}".encode()).hexdigest()
    return {"transcript_path_sha256": identity, "offset_bytes": offset,
            "completion_marker": marker}


def _covered_offset(scan: dict | None, transcript: Path) -> int | None:
    """The offset ``scan`` proves for this transcript, or None if it proves nothing.

    The prefix is hashed again, because a replaced transcript can keep its path and
    exceed the old length.
    """
    if not isinstance(scan, dict) or type(scan.get("offset_bytes")) is not int:
        return None
    remaining = offset = scan["offset_bytes"]
    digest = hashlib.sha256()
    with transcript.open("rb") as handle:
        while remaining > 0:
            block = handle.read(min(remaining, 1 << 20))
            if not block:
                return None  # past the end: rotated or truncated
            digest.update(block)
            remaining -= len(block)
    expected = _checkpoint(transcript, offset, digest.hexdigest())
    return offset if all(scan.get(key) == value for key, value in expected.items()) else None


def _content(record: dict):
    message = record.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _record_text(record: dict) -> str:
    content = _content(record)
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(block["text"] for block in content
                     if isinstance(block, dict) and isinstance(block.get("text"), str))


def _parse_record(raw: bytes) -> dict | None:
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def _scan_transcript(transcript: Path, start: int, loads: list[dict]) -> dict:
    """Append slash loads found after ``start`` to ``loads``; return the checkpoint.

    A load is a command record followed, as the next user record, by the ``isMeta``
    expansion whose parent it is. The command record may itself be ``isMeta``, without a
    slash, when the harness invokes the skill. The parent link matters: ``/clear`` and
    other local commands are routinely followed by unrelated ``isMeta`` records.

    Anything that might be a load but does not have that shape raises ``ScanIncomplete``
    at the end, so an unfamiliar transcript never proves an empty list. The loads that are
    plain are still in ``loads``.
    """
    digest = hashlib.sha256()
    position = line = 0
    pending = None  # (name, uuid, no arguments) of a command whose next user record is still unread
    doubts = []
    with transcript.open("rb") as handle:
        end = os.fstat(handle.fileno()).st_size
        while position < end:
            raw = handle.readline(end - position)
            digest.update(raw)
            position += len(raw)
            line += 1
            if not raw.endswith(b"\n"):
                doubts.append(f"line {line} is partial")
                break
            if position <= start or not raw.strip():
                continue
            record = _parse_record(raw)
            if record is None:
                doubts.append(f"line {line} is not a readable record")
                continue
            if record.get("type") != "user":
                continue
            content, text = _content(record), _record_text(record)
            command, pending = pending, None
            if not isinstance(content, (str, list)):
                doubts.append(f"line {line} has no message content")
                continue
            meta = record.get("isMeta") is True and not record.get("sourceToolUseID")
            opened = None if record.get("sourceToolUseID") else COMMAND_RECORD.match(text)
            loaded = (command and command[1] and record.get("parentUuid") == command[1]
                      and meta and text and not opened)
            if loaded and command[0] not in LOCAL_COMMANDS:
                loads.append({
                    "name": command[0],
                    # The expansion contains the arguments, and a digest would let someone
                    # confirm a guess at them.
                    "loaded_sha256": hashlib.sha256(
                        text.encode("utf-8", "surrogatepass")).hexdigest()
                    if command[2] and not ARGUMENTS_LINE.search(text) else None,
                    "transcript_ref": f"{transcript.name}:{line}",
                    "loaded_at": record.get("timestamp"),
                })
                continue
            if command and command[0] not in LOCAL_COMMANDS:
                # Refused, misspelled, or run in a fork that left no expansion here.
                doubts.append(f"line {line} follows a command that shows no expansion")
            if opened:
                pending = (opened.group(1), record.get("uuid"), _shows_no_arguments(text))
            elif text.lstrip().startswith("<command-"):
                doubts.append(f"line {line} is an unfamiliar command record")
            elif meta and (loaded or isinstance(content, list)
                           or text.startswith(SKILL_EXPANSION_PREFIX)):
                doubts.append(f"line {line} is an unexplained expansion")
    if pending and pending[0] not in LOCAL_COMMANDS:
        doubts.append("the last command has no following record yet")
    if doubts:
        raise ScanIncomplete(f"{doubts[0]} ({len(doubts)} in total)")
    return _checkpoint(transcript, position, digest.hexdigest())


def _skill_calls(transcript: Path, end: int | None = None) -> tuple[set[str], bool]:
    """Names of the Skill tool calls that may have loaded a skill, and whether all were read.

    A call whose result is an error loaded nothing. One without a result yet might have.
    """
    calls: dict[str, str] = {}
    refused: set[str] = set()
    explained = True
    expansions = set()
    with transcript.open("rb") as handle:
        while end is None or handle.tell() < end:
            raw = handle.readline() if end is None else handle.readline(end - handle.tell())
            if not raw:
                break
            # Skip the bulk of a transcript without parsing it.
            if not (b'"Skill"' in raw or b"sourceToolUseID" in raw
                    or (calls and b'"tool_result"' in raw)):
                continue
            record = _parse_record(raw)
            if record is None:
                explained = False
                continue
            source = record.get("sourceToolUseID")
            if source and _record_text(record).startswith(SKILL_EXPANSION_PREFIX):
                expansions.add(source)
            content = _content(record)
            for block in content if isinstance(content, list) else ():
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("name") == "Skill":
                    given = block.get("input")
                    name = given.get("skill") if isinstance(given, dict) else None
                    if isinstance(name, str) and isinstance(block.get("id"), str):
                        calls[block["id"]] = name
                    else:
                        explained = False
                elif block.get("type") == "tool_result" and block.get("is_error") is True:
                    refused.add(block.get("tool_use_id"))
    explained = explained and expansions <= set(calls)
    return {name for call, name in calls.items()
            if call not in refused or call in expansions}, explained


def scan_skills(bindings_dir: Path, session_id: str, transcript: Path, *,
                cwd: Path) -> dict | None:
    """Record slash-loaded skills and how far the transcript has been read (#2488).

    Called from the Stop and SubagentStop hooks. ``native-slash`` becomes ``observed``
    only through the end of a complete scan. Any failure sets it to ``unknown`` and
    leaves the previous checkpoint, which still covers its own prefix. A scan that cannot
    get the lock writes nothing, and the unscanned tail reads as unknown. Never raises.
    """
    path = bindings_dir / f"{session_id}.json"
    if not path.is_file():
        return None  # no binding: nothing claims coverage for this session
    try:
        with _locked_binding(path, SCAN_LOCK_SECONDS) as binding:
            if (binding.get("harness") or {}).get("name") != "claude":
                return binding
            instructions = binding.setdefault("instructions", {})
            loads: list[dict] = []
            scan = None
            try:
                if transcript.stem != session_id:
                    raise ScanIncomplete("the transcript belongs to another session")
                start = _covered_offset(instructions.get("skill_scan"), transcript) or 0
                scan = _scan_transcript(transcript, start, loads)
            except Exception as exc:
                print(f"session_binding: skill scan incomplete for {session_id}: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
            for load in loads:
                _add_skill(instructions, {**_resolve_skill(load["name"], cwd), **load,
                                          "loaded_at": load["loaded_at"] or _now(),
                                          "observed_via": "native-slash"})
            if scan:
                instructions["skill_scan"] = {**scan, "completed_at": _now()}
            coverage = instructions.setdefault("skill_coverage", [])
            row = next((r for r in coverage if r.get("path") == "native-slash"), None)
            if row is None:  # a binding written before coverage existed
                row = {"path": "native-slash", "qualified_by": "agentops#2488", "guard": None,
                       "mechanism": "Stop|SubagentStop:transcript-expansion"}
                coverage.append(row)
            row["status"] = "observed" if scan else "unknown"
            return binding
    except Exception as exc:  # a hook must not cost the session
        print(f"session_binding: cannot scan skills for session {session_id}: {exc}",
              file=sys.stderr)
        return None


def _skills_through(skills: list[dict], transcript: Path, end: int,
                    called: set[str]) -> tuple[list[dict], bool]:
    """The recorded loads made before ``end``, and whether every load could be placed."""
    with transcript.open("rb") as handle:
        lines = handle.read(end).count(b"\n")
    called_ever, _ = _skill_calls(transcript)
    kept, placed = [], True
    for entry in skills:
        if entry.get("observed_via") == "native-slash":
            if int(entry["transcript_ref"].rpartition(":")[2]) <= lines:
                kept.append(entry)
        elif entry.get("name") in called:
            kept.append(entry)
        elif entry.get("name") not in called_ever:
            placed = False  # a subagent's call: its time in this transcript is not known
    return kept, placed


def read_skills(binding: dict, transcript: Path | None = None, *,
                boundary: int | None = None) -> dict:
    """The recorded skills, and whether the list is complete at ``boundary``.

    ``boundary`` is a transcript byte offset, by default its current end; loads after it
    are left out. ``complete`` is false whenever any in-use path is not proven there; an
    empty list then means "unknown", not "none". Use this instead of reading
    ``instructions.skills`` directly.

    The Skill tool recorder can fail like any hook, so ``skill-tool`` counts as observed
    only if every Skill call in the transcript and its subagents' transcripts is recorded.
    """
    instructions = binding.get("instructions") or {}
    skills = instructions.get("skills") or []
    rows = {row["path"]: row for row in instructions.get("skill_coverage") or []}
    in_use = IN_USE_SKILL_PATHS.get((binding.get("harness") or {}).get("name"), ())
    paths = {}
    for path in in_use:
        row = rows.get(path) or {}
        status = row.get("status", "unknown")
        paths[path] = "guarded" if status == "unobserved" and row.get("guard") else status

    scanned = calls_recorded = False
    if transcript is not None:
        try:
            size = transcript.stat().st_size
            end = size if boundary is None else boundary
            if 0 <= end <= size:
                covered = _covered_offset(instructions.get("skill_scan"), transcript)
                scanned = covered is not None and end <= covered
                called, calls_recorded = _skill_calls(transcript, end)
                recorded = {entry.get("name") for entry in skills
                            if entry.get("observed_via", "skill-tool") == "skill-tool"}
                calls_recorded = calls_recorded and called <= recorded
                for child in (transcript.with_suffix("") / "subagents").rglob("*.jsonl"):
                    inner, read = _skill_calls(child)
                    calls_recorded = calls_recorded and read and inner <= recorded
                if end < size:
                    skills, placed = _skills_through(skills, transcript, end, called)
                    calls_recorded = calls_recorded and placed
        except (OSError, ValueError, KeyError, AttributeError):
            scanned = calls_recorded = False
    for path, proven in (("native-slash", scanned), ("skill-tool", calls_recorded)):
        if paths.get(path) == "observed" and not proven:
            paths[path] = "unknown"
    complete = bool(paths) and all(s in ("observed", "guarded") for s in paths.values())
    return {"complete": complete, "skills": skills, "paths": paths,
            "status": "loaded" if skills else "none-loaded" if complete else "unknown"}


def build(event: dict, *, records_dir: Path, hostname: str | None = None,
          harness: str = "unknown") -> dict:
    if not isinstance(event, dict) or not isinstance(event.get("session_id"), str):
        raise ValueError("SessionStart payload carries no string session_id")
    session_id = event["session_id"].strip()
    if not session_id:
        raise ValueError("SessionStart payload carries no session_id")
    if Path(session_id).name != session_id or "\\" in session_id or session_id in (".", ".."):
        raise ValueError("session_id must be a filename, not a path")
    if harness not in ("claude", "codex", "unknown"):
        raise ValueError("harness must be an explicit supported launcher or unknown")
    cwd = Path(event.get("cwd") or os.getcwd())
    host = hostname or socket.gethostname()
    return {
        "schema_version": SCHEMA_VERSION,
        "binding_id": str(uuid.uuid4()),
        "runtime_session_id": session_id,
        "resolved_at": _now(),
        "harness": {"name": harness},
        "attribution": {
            "source": f"{harness}-hook" if harness != "unknown" else "unknown-session",
            "actor": f"{harness}-hook" if harness != "unknown" else "unknown-session",
            "resolution_source": "explicit-launcher" if harness != "unknown" else "unobserved",
        },
        # The entry that created the binding, recorded once. `source` is a property of
        # an *entry* (startup, resume, clear, compact), not of the session, so it is
        # excluded from the immutable comparison below -- the first version of this put
        # it inside `harness` and every resume then read as a contradiction, which is a
        # fail-closed rule earning its way to being routed around.
        "created_at_entry": {"source": str(event.get("source") or "unknown")},
        "actor": {
            "os_user": pwd.getpwuid(os.getuid()).pw_name,
            "uid": os.getuid(),
        },
        "host": {"hostname": host},
        "environment": _environment(records_dir, host),
        "workspace": {"cwd": str(cwd), "project": _project(cwd)},
        "entitlement": {
            "settings_sources": _settings_sources(cwd, harness),
            "resolution_source": "declared-layers",
        },
        "instructions": _instructions(cwd, harness),
    }


#: Fields whose value is a property of the *session*, not of the moment it was written.
#: A second SessionStart -- resume, clear, compact -- must agree on every one of these.
IMMUTABLE_FIELDS = ("runtime_session_id", "harness", "actor", "host", "environment",
                    "workspace", "entitlement")
#: Recorded, deliberately not compared. See `created_at_entry` in `build`.
#: `instructions` is an observation of the entry, not a property of the session: an
#: AGENTS.md/CLAUDE.md edit between resumes is legitimate, and a binding written before
#: the field existed has none -- comparing it would fail every resume closed.
PER_ENTRY_FIELDS = ("binding_id", "resolved_at", "created_at_entry", "instructions")


def contradictions(existing: dict, candidate: dict) -> list[str]:
    return [
        field for field in IMMUTABLE_FIELDS
        if existing.get(field) != candidate.get(field)
    ]


def record_attribution_conflict(path: Path, existing: dict, candidate: dict) -> None:
    """Preserve the historical binding; append a digest-bound contrary observation.

    This is diagnostic, not an authority to replace the original observation.
    Multiple launchers remain distinct records and can never silently resolve it.
    """
    record = {
        "schema_version": "session-binding-attribution-conflict/v1",
        "runtime_session_id": candidate["runtime_session_id"],
        "binding_sha256": _digest(path),
        "recorded_harness": existing.get("harness", {}).get("name", "unknown"),
        "observed_harness": candidate["harness"]["name"],
        "observed_attribution": candidate["attribution"],
    }
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":"))
    identity = hashlib.sha256(encoded.encode()).hexdigest()
    directory = path.parent / ".attribution-conflicts" / candidate["runtime_session_id"]
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (identity + ".json")
    # Exclusive create: an identical reentry adds no record; never rewrite evidence.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                     prefix=".pending-", delete=False) as handle:
        json.dump({**record, "observed_at": _now()}, handle, sort_keys=True, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
        temporary = Path(handle.name)
    try:
        os.link(temporary, target)  # whole record, exclusive publication
    except FileExistsError:
        pass
    finally:
        temporary.unlink()


def read_attribution(path: Path, binding: dict, *, expected_harness: str | None = None) -> dict:
    """Derived join guard. Legacy/unobserved/contradictory records stay unknown.

    Persisted launcher attribution is a historical observation, not proof of the
    current launch. A current claim needs a fresh explicit launcher comparison;
    without it the harness remains unknown, even when a failed write left no
    conflict sidecar. No guessed ID shapes, transcript parsing or history rewrite.
    """
    if expected_harness not in (None, "claude", "codex"):
        raise ValueError("fresh launcher comparison must name claude or codex")
    name = binding.get("harness", {}).get("name", "unknown")
    attribution = binding.get("attribution", {})
    verified = (name in ("claude", "codex") and
                attribution == {"source": f"{name}-hook", "actor": f"{name}-hook",
                                "resolution_source": "explicit-launcher"})
    conflicts = []
    directory = path.parent / ".attribution-conflicts" / path.stem
    for conflict_path in sorted(directory.glob("*.json")):
        record = json.loads(conflict_path.read_text())
        if record.get("runtime_session_id") != binding.get("runtime_session_id"):
            raise ValueError("attribution conflict session mismatch")
        conflicts.append({"path": str(conflict_path),
                          "binding_matches": record.get("binding_sha256") == _digest(path),
                          "observed_harness": record.get("observed_harness", "unknown")})
    mismatch = expected_harness is not None and name != expected_harness
    if conflicts or mismatch:
        status = "contradicted"
    elif not verified:
        status = "unobserved"
    elif expected_harness is None:
        status = "comparison-unavailable"
    else:
        status = "observed"
    return {"harness": name if status == "observed" else "unknown",
            "recorded_harness": name,
            "historical_status": "observed" if verified else "unobserved",
            "expected_harness": expected_harness,
            "status": status, "conflicts": conflicts}


def publish(binding: dict, *, quiet: bool = False) -> None:
    """Record the binding as an observation. Never fatal: telemetry is not the run."""
    auditctl = auditctl_resolve.resolve(quiet_when_absent=quiet)
    if auditctl is None:
        return
    metadata = json.dumps({
        "binding_id": binding["binding_id"],
        "runtime_session_id": binding["runtime_session_id"],
        "harness": binding["harness"]["name"],
        "attribution": binding.get("attribution"),
        "environment_id": (binding["environment"]["record"] or {}).get("id"),
        "environment_resolution": binding["environment"]["resolution_source"],
        "project_id": binding["workspace"]["project"].get("project_id"),
        "settings_sources": [
            {"scope": s["scope"], "present": s["present"], "sha256": s["sha256"]}
            for s in binding["entitlement"]["settings_sources"]
        ],
    })
    summary = (
        f"session bound in {Path(binding['workspace']['cwd']).name}: "
        f"env {(binding['environment']['record'] or {}).get('id') or 'unresolved'}, "
        f"{sum(1 for s in binding['entitlement']['settings_sources'] if s['present'])}"
        " settings layers"
    )
    attribution = binding.get("attribution") or {"source": "unknown-session", "actor": "unknown-session"}
    subprocess.run(
        [auditctl, "add", "--type", "session.binding", "--source", attribution["source"],
         "--actor", attribution["actor"], "--summary", summary, "--metadata", metadata],
        capture_output=True, check=False,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bindings-dir", type=Path,
                        default=Path(os.environ.get(
                            "AGENTOPS_SESSION_BINDING_DIR",
                            "/projects/dev/.claude/state/session-bindings")))
    parser.add_argument("--records-dir", type=Path,
                        default=Path(__file__).resolve().parents[1]
                        / "environment-record")
    parser.add_argument("--hostname", help="override the detected hostname (for testing)")
    parser.add_argument("--no-publish", action="store_true")
    parser.add_argument("--read-attribution", metavar="SESSION",
                        help="read effective attribution and historical conflict flags without writing")
    parser.add_argument("--harness", choices=("claude", "codex", "unknown"), default="unknown",
                        help="trusted launcher attribution; never inferred from event text or IDs")
    parser.add_argument("--record-skill", action="store_true",
                        help="PostToolUse mode: append an observed skill digest to "
                             "an existing binding, from a payload keyed on the "
                             "Skill tool")
    parser.add_argument("--scan-skills", action="store_true",
                        help="Stop/SubagentStop mode: record slash-loaded skills from the "
                             "payload's transcript and how far it was read")
    parser.add_argument("--read-skills", metavar="SESSION",
                        help="print recorded skills and whether the list is complete, "
                             "without writing; needs --transcript to prove completeness")
    parser.add_argument("--transcript", type=Path, help="with --read-skills")
    parser.add_argument("--boundary", type=int, metavar="BYTES",
                        help="with --read-skills: judge completeness at this transcript "
                             "offset instead of its current end")
    args = parser.parse_args(argv)

    if args.read_attribution is not None:
        session = args.read_attribution
        if not session or Path(session).name != session or "\\" in session or session in (".", ".."):
            parser.error("session_id must be a filename, not a path")
        path = args.bindings_dir / (session + ".json")
        if not path.is_file():
            print(json.dumps({"harness": "unknown", "status": "unobserved", "binding_found": False}))
        else:
            try:
                binding = json.loads(path.read_text())
                if binding.get("runtime_session_id") != session:
                    raise ValueError("binding runtime_session_id mismatch")
                print(json.dumps({**read_attribution(
                    path, binding, expected_harness=None if args.harness == "unknown" else args.harness),
                    "binding_found": True}))
            except (OSError, ValueError, TypeError) as exc:
                print(f"session_binding: unreadable attribution: {exc}", file=sys.stderr)
                return 2
        return 0

    if args.read_skills is not None:
        session = args.read_skills
        if not session or Path(session).name != session or "\\" in session or session in (".", ".."):
            parser.error("session_id must be a filename, not a path")
        try:
            path = args.bindings_dir / f"{session}.json"
            binding = json.loads(path.read_text()) if path.is_file() else {}
            print(json.dumps(read_skills(binding, args.transcript, boundary=args.boundary)))
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            print(f"session_binding: unreadable skills: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.scan_skills:
        try:
            event = json.loads(sys.stdin.read() or "{}")
            session_id, transcript = event["session_id"], event["transcript_path"]
            if not transcript or Path(session_id).name != session_id:
                raise ValueError("no transcript, or session_id is not a filename")
            cwd = Path(event.get("cwd") or os.getcwd())
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f"session_binding: unusable Stop payload: {exc!r}", file=sys.stderr)
            return 0  # a hook must not cost the session
        scan_skills(args.bindings_dir, session_id, Path(transcript), cwd=cwd)
        return 0

    if args.record_skill:
        try:
            event = json.loads(sys.stdin.read() or "{}")
        except json.JSONDecodeError as exc:
            print(f"session_binding: unreadable PostToolUse payload: {exc}",
                  file=sys.stderr)
            return 0  # a hook must not cost the session
        if event.get("tool_name") != "Skill":
            return 0
        session_id = (event.get("session_id") or "").strip()
        skill_name = (event.get("tool_input") or {}).get("skill")
        if not session_id or not skill_name:
            return 0
        cwd = Path(event.get("cwd") or os.getcwd())
        record_skill(args.bindings_dir, session_id, skill_name, cwd=cwd)
        return 0

    try:
        event = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        print(f"session_binding: unreadable SessionStart payload: {exc}", file=sys.stderr)
        return 0  # a hook must not cost the session its start

    try:
        binding = build(event, records_dir=args.records_dir, hostname=args.hostname,
                        harness=args.harness)
    except ValueError as exc:
        print(f"session_binding: {exc}", file=sys.stderr)
        return 0

    args.bindings_dir.mkdir(parents=True, exist_ok=True)
    path = args.bindings_dir / f"{binding['runtime_session_id']}.json"

    with path.with_suffix(".json.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return store_binding(path, binding, no_publish=args.no_publish)


def store_binding(path: Path, binding: dict, *, no_publish: bool) -> int:
    """Caller holds the same stable lock inode used by record_skill."""
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            existing = {}
        differing = contradictions(existing, binding)
        if differing:
            if "harness" in differing:
                try:
                    record_attribution_conflict(path, existing, binding)
                except OSError as exc:
                    # Telemetry cannot stop the harness. Readers require a fresh
                    # comparison and never mistake absent sidecars for agreement.
                    print(f"session_binding: could not persist attribution conflict: {exc}",
                          file=sys.stderr)
            # Fail closed and say which fields. The contract forbids silently
            # preferring one of two incompatible resolutions; that preference is
            # exactly what wrote correct indexes and misplaced shards in August.
            print(
                "session_binding: contradiction on re-entry to session "
                f"{binding['runtime_session_id']}: {', '.join(differing)} differ from "
                f"the binding resolved at {existing.get('resolved_at')}",
                file=sys.stderr,
            )
            return 1
        return 0  # already bound, and it agrees

    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(binding, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)  # atomic: a whole binding or none
    if not no_publish:
        publish(binding, quiet=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
