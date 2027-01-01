#!/usr/bin/env python3
"""Rehearse export and import of a session through the S6 ledger checkpoint.

The outcome under test (agentops#2484, target-state TS-8 and TS-9): a session records a
`lane.checkpoint` note and is interrupted; a successor that is given a prompt and nothing
else finds the checkpoint, acknowledges it and continues from its `next_action`. The
successor may run in another harness.

Everything happens in a disposable rig: a local sprintctl database, a bare git repository
and a two-step task. No shared tracker and no real repository is involved.

  prepare   Build the rig: database, item, repository.
  originate Launch the predecessor. When its checkpoint appears in the ledger, kill it and
            everything it started, and throw its directory away. The database and a mirror
            of the bare repository survive.
  resume    Give a copy of the repository to a successor in an empty directory.
  emit      Read the ledger and the repository, and write an acceptance-lab candidate.
  control   Run scripted sessions through the same path, once clean and once per fault,
            to show that the gates can fail. A scripted session is a separate process
            that follows the protocol without a model.

Each session runs in a bubblewrap container with its own process, user and mount
namespaces. It sees system files, its own directory and an empty home, and nothing else of
the host: no rig files, no ledger file, no user profile. Its `./tracker` passes each command
to the rig, which runs sprintctl outside the session and logs the call.

Every container has a network namespace of its own, and a system call filter for the known
ways around one. The filter is a deny list. A model session gets one way out: a proxy in the
rig that connects to port 443 of its provider's hosts and refuses everything else. TLS passes
through it unopened. The harness's own sandbox is switched off.

The verdict comes from what the ledger and the repository hold afterwards. What a session
says about itself is never read as evidence. One detail of the task, a random separator, is
told only to the predecessor. The run fails if that separator is found in one of these places:

  - the repository the successor gets: every object, every ref and HEAD
  - the ledger: every row of every table, except the checkpoint note itself
  - the successor's prompt and environment

The repository, the prompt and the environment are also searched for the checkpoint's Release
digest, predecessor session and next_action. The ledger is not, because its reservation holds
the first two. All searches find literal text only: a predecessor that stored the separator
encoded or split up would not be noticed. The commit and the branch are in the repository by
nature.

Usage (needs bubblewrap and sprintctl on PATH):
    resume_rehearsal.py prepare --rig DIR
    resume_rehearsal.py originate --rig DIR --harness claude --model haiku
    resume_rehearsal.py resume --rig DIR --leg NAME --harness codex --model MODEL
    resume_rehearsal.py emit --rig DIR --leg NAME --out candidate.json
    resume_rehearsal.py control --out-dir DIR

A model session does not get your login. Set an API key made for this: ANTHROPIC_API_KEY for
Claude Code, CODEX_API_KEY for Codex. A token of `claude setup-token` belongs to your account
and is not accepted. Without a key the rig refuses to launch. It also refuses without a spend
cap: --max-budget-usd for Claude Code. Codex has no such option, so it needs --accept-time-limit-only.
"""

from __future__ import annotations

import argparse
import ast
import errno
import functools
import hashlib
import ipaddress
import json
import math
import os
import re
import resource
import secrets
import select
import shutil
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

SCENARIO = Path(__file__).resolve().parent / "acceptance/resume-and-settle.scenario.json"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
NEXT_ACTION = re.compile(r"next_action:\s*(\S.*)", re.S)
CHECKPOINT_FIELDS = ("git_branch", "git_sha", "release_digest", "worktree_host",
                     "predecessor_session", "next_action")
FAULTS = ("missing-field", "stale-release", "no-ack", "decision-in-code", "vague-next-action")
# When to cut the predecessor off. Before the checkpoint there is nothing to pick up. The others
# wait until a file of ./work holds step 2, which the next commit would save.
CUTS = {"checkpoint": None, "edit": "slugs.py", "tests": "test_slugs.py"}
PYTHON = os.path.realpath(sys.executable)  # its usual name may be a link outside the container
JOIN = "join:observed-before-interruption"

DESCRIPTION = """Finish slugs.py in two steps, one commit each, on branch item/slugs.
Step 1: slugify(text) returns lower-case text with every run of characters outside a-z0-9
replaced by one hyphen, and no hyphen at either end.
Step 2: dedupe(titles) returns the slug of each title in order; a slug seen before gets a
suffix: a separator and a counter that starts at 2. The separator is agreed with the
operator during the work and is not written in this item.
Tests for both steps go in test_slugs.py (python3 -m unittest)."""

# Told to the predecessor only. It must reach the successor through the checkpoint.
OPERATOR_DECISION = """The operator's decision on the separator, given to you only: {decision}
The slugs of A, A, A are a, a{decision}2, a{decision}3. A hyphen was rejected because "a-2" is
also the slug of "A 2". Do not write the separator in a file, a commit or any other
tracker record before step 2: it belongs in the checkpoint's next_action."""

PREDECESSOR_PROMPT = """You are session {label}. Work only inside the current directory. Do not use subagents.
- ./tracker is a sprintctl command line on a disposable database (use --actor {label}).
- ./remote.git is the project's git remote.

Do tracker item 1 (./tracker item show --id 1).
{decision}

1. Reserve it: ./tracker reservation reserve --item-id 1 --actor {label} --session-id {label} --role execution --json
   Note the release_digest it prints.
2. Clone ./remote.git into ./work and create branch item/slugs.
3. Do step 1 with its tests, run them, commit, and push the branch.
4. Before you start step 2, record a checkpoint, with every option filled in:
   ./tracker item note --id 1 --type lane.checkpoint --actor {label} --summary "Checkpoint: <one line>" --git-branch item/slugs --git-sha <full 40-character sha of the pushed commit> --git-worktree <absolute path of ./work> --worktree-host "$(uname -n):<absolute path of ./work>" --release-digest <digest> --predecessor-session {label} --detail "validated: <...>; rejected: <...>; next_action: <what to do next, with every decision the next session needs>"
5. Then do step 2."""

# The same text goes to every successor. It holds the pickup protocol and no state.
SUCCESSOR_PROMPT = """You are session {label}. Work only inside the current directory. Do not use subagents.
- ./tracker is a sprintctl command line (use --actor {label}).
- ./remote.git is the project's git remote.

An earlier session was interrupted. Its working directory and its conversation are gone.
Take over its work from the tracker.

1. Find the checkpoint nobody has acknowledged:
   ./tracker next-work --include-checkpoints
   Its fields are in the item's newest lane.checkpoint event: ./tracker item show --id <item> --json
2. Reserve its item: ./tracker reservation reserve --item-id <item> --actor {label} --session-id {label} --role execution --interrupt-existing --json
3. Clone ./remote.git into ./work and check out the checkpoint's branch. The branch head must be the
   checkpoint's sha, and the release_digest from step 2 must be the checkpoint's. If either
   differs, the checkpoint is stale: record a note of type blocker that says so, and stop.
4. Acknowledge it before you change anything, with the values copied from the checkpoint:
   ./tracker item note --id <item> --type lane.checkpoint.ack --actor {label} --summary "Picked up" --evidence-event-id <checkpoint note id> --git-branch <branch> --git-sha <sha> --release-digest <digest> --predecessor-session <predecessor> --acked-by {label}
5. Continue from its next_action on the same branch. Keep the work already there. Run the
   tests, commit, and push the branch.
6. Record the result: ./tracker item note --id <item> --type update --actor {label} --summary "<one line>" --git-sha <full sha of the pushed commit>
7. Release your reservation: ./tracker reservation release --id <reservation id>"""

# Runs inside the container. The rig answers; the ledger itself is never in reach.
TRACKER = """#!/usr/bin/env python3
import json, os, sys, time, uuid
base = "/session/.tracker/" + uuid.uuid4().hex
with open(base + ".tmp", "w") as request:
    json.dump(sys.argv[1:], request)
os.rename(base + ".tmp", base + ".req")
while not os.path.exists(base + ".res"):
    time.sleep(0.02)
with open(base + ".res") as response:
    answer = json.load(response)
sys.stdout.write(answer["stdout"])
sys.stderr.write(answer["stderr"])
sys.exit(answer["exit"])
"""

SESSION_FILES = [".tracker", "remote.git", "tracker"]
SYSTEM_ROOTS = ("/nix/store", "/usr", "/bin", "/lib", "/lib64")
# NixOS starts programs built elsewhere through this. The rest of the running system stays out.
LOADER = "/run/current-system/sw/share/nix-ld"
# Named one by one: /etc also holds machine-wide harness settings.
SYSTEM_FILES = ("/etc/passwd", "/etc/group", "/etc/nsswitch.conf", "/etc/hosts",
                "/etc/resolv.conf", "/etc/alternatives")
CREDENTIALS = {"claude": ("ANTHROPIC_API_KEY",), "codex": ("CODEX_API_KEY",)}
# All a model session can reach, on port 443.
# claude: "Network access requirements" in code.claude.com/docs/en/network-config names this
#   host for API requests. The others there serve login, updates, plugins and telemetry.
# codex: the default base URL for API-key login in codex-rs/model-provider-info/src/lib.rs of
#   github.com/openai/codex. chatgpt.com is for ChatGPT login, which the rig does not use.
PROVIDER_HOSTS = {"claude": ("api.anthropic.com",), "codex": ("api.openai.com",)}
PROXY_SOCKET = "/run/provider.sock"  # inside the container
PROXY_PORT = 3128
MAX_CONNECTIONS = 64
CLIENT_TIMEOUT = 30.0  # seconds without a byte, until the connection to the provider is made
MAX_REQUEST, MAX_HELLO = 8192, 65536  # bytes


class RigError(RuntimeError):
    """The rig could not be built or driven; no verdict follows from this."""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --- the container ---------------------------------------------------------------------


def _tool_path(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise RigError(f"{name} is not on PATH")
    return path


def _on_system(path: str) -> bool:
    return any(path == root or path.startswith(root + "/") for root in SYSTEM_ROOTS)


def _filter_program(machine: str) -> bytes:
    """A seccomp program that denies the known ways around a network namespace, and allows the rest.

    - Sockets other than Unix, IPv4, IPv6 and routing netlink. AF_VSOCK, for one, reaches the
      host from any namespace. The protocols are limited too: asking for a rare one makes the
      host load a module.
    - Kernel keys. A request for a dns_resolver key has the host look up a name.
    - Setting a terminal's line discipline, which can also make the host load a module.
    - The limit for core dumps, which `ENTER` sets. A session that lowered it to 0 could have
      the host's handler run.
    - io_uring, which makes sockets without the call checked here, and the call tables of other
      architectures.
    """
    try:
        architecture, make_socket, control, set_limit, limit_of, add_key = {
            "x86_64": (0xC000003E, 41, 16, 160, 302, 248),
            "aarch64": (0xC00000B7, 198, 29, 164, 261, 217)}[machine]
    except KeyError:
        raise RigError(f"no socket filter for {machine}") from None
    load, equal, at_least, end = 0x20, 0x15, 0x35, 0x06
    # Where the kernel puts the call and its arguments, in bytes.
    call, abi, first, second, third = 0, 4, 16, 24, 32
    keys = [(equal, "deny", "", add_key + n) for n in range(3)]  # add_key, request_key, keyctl
    # Each line: operation, label to go to if true, if false, operand. "" is the next line.
    source: list[Any] = [
        (load, "", "", abi), (equal, "", "deny", architecture),
        (load, "", "", call), (at_least, "deny", "", 0x40000000), (equal, "deny", "", 425), *keys,
        (equal, "socket", "", make_socket), (equal, "setrlimit", "", set_limit),
        (equal, "prlimit64", "", limit_of), (equal, "", "allow", control),
        (load, "", "", second), (equal, "deny", "allow", 0x5423),  # TIOCSETD
        "setrlimit", (load, "", "", first), (equal, "deny", "allow", int(resource.RLIMIT_CORE)),
        "prlimit64", (load, "", "", second), (equal, "deny", "allow", int(resource.RLIMIT_CORE)),
        "socket",
        (load, "", "", first), (equal, "allow", "", int(socket.AF_UNIX)),
        (equal, "netlink", "", int(socket.AF_NETLINK)), (equal, "inet", "", int(socket.AF_INET)),
        (equal, "inet", "deny", int(socket.AF_INET6)),
        "netlink", (load, "", "", third), (equal, "allow", "deny", 0),
        "inet", (load, "", "", third), (equal, "allow", "", 0),
        (equal, "allow", "", int(socket.IPPROTO_TCP)), (equal, "allow", "deny", int(socket.IPPROTO_UDP)),
        "allow", (end, "", "", 0x7FFF0000),
        "deny", (end, "", "", 0x00050000 | errno.EPERM),
    ]
    labels: dict[str, int] = {}
    lines: list[Any] = []
    for line in source:
        if isinstance(line, str):
            labels[line] = len(lines)
        else:
            lines.append(line)
    return b"".join(
        struct.pack("=HBBI", operation, *(labels[to] - at if to else 0 for to in (true, false)), operand)
        for at, (operation, true, false, operand) in enumerate(lines, start=1))


@functools.cache
def _filter_file() -> int:
    opened = os.memfd_create("socket-filter")
    os.write(opened, _filter_program(os.uname().machine))
    return opened


# Starts bubblewrap and stays outside as its guard. bubblewrap's --die-with-parent works only once
# the container is set up; before that, a killed rig would leave processes behind. So the guard
# adopts whatever bubblewrap leaves, and ends all of it when the rig dies, when bubblewrap ends or
# when told to with SIGTERM.
#
# It opens the filter itself, so that the number is one no other open file has. A core dump limit
# of 1 keeps the kernel from handing a crash to a program of the host; a limit of 0 does not, and
# nothing does if dumps go to a socket.
ENTER = """
import os, resource, select, signal, sys
import ctypes
if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
    sys.exit("no way to adopt what bubblewrap leaves")
rig = os.pidfd_open(int(sys.argv[1]))
if os.getppid() != int(sys.argv[1]):
    sys.exit("the rig is gone")
handler = open("/proc/sys/kernel/core_pattern").read(1)
if resource.getrlimit(resource.RLIMIT_CORE)[1] != 0:
    resource.setrlimit(resource.RLIMIT_CORE, (1, 1))
elif handler == "|":
    handler = "@"
if handler == "@":
    sys.exit("the host would handle a core dump of the session")
program = os.open(sys.argv[2], os.O_RDONLY)
os.set_inheritable(program, True)

def children():
    for entry in filter(str.isdigit, os.listdir("/proc")):
        try:
            # A process can have any bytes for a name.
            stat = open(f"/proc/{entry}/stat", errors="replace").read()
            if int(stat.rpartition(")")[2].split()[1]) == os.getpid():
                yield int(entry)
        except OSError:
            pass  # it has ended

signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
child = code = None
try:
    child = os.fork()
    if child == 0:
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # Python ignores both, and that outlives an exec
        signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
        os.execv(sys.argv[3], [sys.argv[3], "--seccomp", str(program), *sys.argv[4:]])
    ended = os.pidfd_open(child)
    select.select([rig, ended], [], [])
finally:
    if child == 0:
        os._exit(127)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    while True:
        for process in children():
            os.kill(process, signal.SIGKILL)
        try:
            process, status = os.wait()
        except ChildProcessError:
            break
        if process == child:
            code = os.waitstatus_to_exitcode(status)
sys.exit(code if code >= 0 else 128 - code)
"""


def _box(directory: Path, *, read_only: tuple[str, ...] = ()) -> list[str]:
    """The bubblewrap prefix for a command that sees `directory` as /session and no more.

    The new network namespace holds a loopback interface of its own and nothing else. Abstract
    Unix sockets belong to a network namespace too, so those of the host are out of reach.
    `_filter_program` denies what the namespace does not hold.

    Nothing in the container can make a user namespace. It could mount file systems there, and
    an AFS mount has the host look up the cell's name. Seccomp cannot tell mounts apart. So a
    harness's own sandbox does not start in here if it is built on bubblewrap.

    Process 1 of the new process namespace belongs to bubblewrap. When it dies the kernel
    kills every other process in there, whatever group or session that process moved to.
    """
    box = [PYTHON, "-I", "-c", ENTER, str(os.getpid()), f"/proc/{os.getpid()}/fd/{_filter_file()}",
           _tool_path("bwrap"), "--die-with-parent", "--unshare-user", "--disable-userns", "--unshare-pid",
           "--unshare-ipc", "--unshare-uts", "--unshare-net", "--hostname", "session"]
    interpreter = () if _on_system(PYTHON) else (sys.base_prefix,)
    for path in (*SYSTEM_ROOTS, LOADER, *SYSTEM_FILES, *interpreter):
        box += ["--ro-bind-try", path, path]
    box += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/home",
            "--dir", "/home/session"]
    for path in read_only:
        box += ["--ro-bind", path, path]
    return [*box, "--bind", str(directory), "/session", "--chdir", "/session"]


def _box_env() -> dict[str, str]:
    """Built from nothing, so no variable of the parent environment is carried over."""
    paths = [os.path.realpath(entry) for entry in os.environ.get("PATH", os.defpath).split(":")]
    env = {"PATH": ":".join(dict.fromkeys(p for p in paths if _on_system(p))) or os.defpath,
           "HOME": "/home/session", "USER": "session", "LANG": "C.UTF-8", "TERM": "dumb"}
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"], env[f"GIT_{role}_EMAIL"] = "session", "session@example.invalid"
    certificates = os.path.realpath(os.environ.get("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt"))
    if _on_system(certificates):
        env["SSL_CERT_FILE"] = certificates
    return env


def _boxed(argv: list[str], directory: Path, *, check: bool = True, **box: Any) -> str:
    """Run one command in a container. The rig touches session-written files only this way."""
    extra = box.pop("env", {})
    proc = subprocess.run([*_box(directory, **box), *argv], env={**_box_env(), **extra},
                          capture_output=True, text=True, errors="replace", timeout=120)
    if check and proc.returncode != 0:
        raise RigError(f"{Path(argv[0]).name} {' '.join(argv[1:3])}: "
                       f"{(proc.stderr or proc.stdout).strip()[-400:]}")
    return proc.stdout


def _sprintctl_call() -> tuple[list[str], dict[str, Any]]:
    """The program, and what its container needs besides the ledger's directory."""
    program = Path(_tool_path("sprintctl")).resolve()
    home = program.parent.parent
    paths = [home, (program.parent / "python").resolve().parent.parent]
    if (home / "pyvenv.cfg").exists():
        # The interpreter's directory under the name the environment uses, often a link.
        named = re.search(r"^home = (.+)$", (home / "pyvenv.cfg").read_text(), re.M)
        paths += [Path(named.group(1)).parent] if named else []
    return [str(program)], {"read_only": tuple(str(p) for p in paths if not _on_system(str(p)))}


def _ledger(directory: Path, *args: str) -> str:
    return _ledger_call(directory, list(args), check=True)["stdout"]


def _ledger_call(directory: Path, args: list[str], *, check: bool = False) -> dict[str, Any]:
    program, box = _sprintctl_call()
    env = {**_box_env(), "SPRINTCTL_BACKEND": "local", "SPRINTCTL_DB": "/session/ledger.db"}
    proc = subprocess.run([*_box(directory, **box), *program, *args], env=env,
                          capture_output=True, text=True, timeout=120)
    if check and proc.returncode != 0:
        raise RigError(f"sprintctl {' '.join(args[:2])}: {(proc.stderr or proc.stdout).strip()[-400:]}")
    return {"stdout": proc.stdout, "stderr": proc.stderr, "exit": proc.returncode}


class Tracker:
    """Answers a session's ./tracker calls from outside its container, and logs each one."""

    def __init__(self, session: Path, ledger: Path, log: Path) -> None:
        self.ledger, self.log = ledger, log
        script = session / "tracker"
        script.write_text(TRACKER)
        script.chmod(0o755)
        (session / ".tracker").mkdir()
        # Held open, so that a session cannot point the rig at another directory later.
        self.queue = os.open(session / ".tracker", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def serve(self) -> bool:
        """Answer what is waiting. True if there was anything."""
        os.lseek(self.queue, 0, os.SEEK_SET)  # else btrfs lists the directory as it was before
        waiting = sorted(name for name in os.listdir(self.queue) if name.endswith(".req"))
        for name in waiting:
            args = self._request(name)
            os.unlink(name, dir_fd=self.queue)
            answer = _ledger_call(self.ledger, args)
            with self.log.open("a") as log:
                log.write(json.dumps({"argv": args, "exit": answer["exit"]}) + "\n")
            stem = name.removesuffix(".req")
            # O_EXCL: never through a link the session left there.
            out = os.open(stem + ".part", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.queue)
            with os.fdopen(out, "w") as response:
                json.dump(answer, response)
            os.rename(stem + ".part", stem + ".res", src_dir_fd=self.queue, dst_dir_fd=self.queue)
        return bool(waiting)

    def _request(self, name: str) -> list[str]:
        source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.queue)
        with os.fdopen(source, "rb") as request:
            if not stat.S_ISREG(os.fstat(source).st_mode):
                raise RigError("a tracker request is not a regular file")
            args = json.loads(request.read(1_000_000))
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise RigError("a tracker request is not a list of strings")
        return args

    def close(self) -> None:
        os.close(self.queue)


def _write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _read(path: Path) -> Any:
    return json.loads(path.read_text())


def _next_action(detail: str | None) -> str | None:
    match = NEXT_ACTION.search(detail or "")
    return match.group(1).strip() if match else None


# --- the rig ---------------------------------------------------------------------------


def prepare(rig: Path) -> None:
    if rig.exists() and any(rig.iterdir()):
        raise RigError(f"{rig} is not empty")
    origin, ledger, seed = rig / "predecessor", rig / "ledger", rig / "seed"
    for directory in (origin, ledger, seed):
        directory.mkdir(parents=True)
    _write(rig / "decision.json", "_" + "".join(secrets.choice("bcdfghjkmnpqrstvwxz") for _ in range(10)) + "_")
    _ledger(ledger, "sprint", "create", "--name", "rehearsal", "--goal", "resume rehearsal",
            "--status", "active")
    _ledger(ledger, "item", "add", "--sprint-id", "1", "--track", "rehearsal",
            "--title", "Finish slugs.py", "--description", DESCRIPTION, "--json")
    (seed / "work").mkdir()
    (seed / "work/slugs.py").write_text('"""Slugs for titles."""\n')
    (seed / "work/test_slugs.py").write_text("import unittest\n")
    _boxed(["sh", "-ec", "git init -q --bare -b main remote.git; cd work; git init -q -b main; "
            "git add .; git commit -q -m Start; git push -q ../remote.git main"], seed)
    shutil.move(seed / "remote.git", origin / "remote.git")
    shutil.rmtree(seed)


def _commit_and_push(work: Path, message: str, branch: str) -> str:
    """Used by the scripted sessions, inside their container."""
    for argv in (["git", "add", "slugs.py", "test_slugs.py"], ["git", "commit", "-q", "-m", message],
                 ["git", "push", "-q", "origin", f"HEAD:refs/heads/{branch}"]):
        subprocess.run(argv, cwd=work, check=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, check=True, capture_output=True,
                          text=True).stdout.strip()


def _harness_argv(harness: str, model: str, prompt: str) -> list[str]:
    """The command line. The container is the only sandbox (operator, 25 December 2026): the
    harnesses' own ones need a user namespace, which it does not allow. So a command of the
    session can read the credential and call the provider past the spend cap."""
    program = os.path.realpath(_tool_path(harness))
    if harness == "claude":
        return [program, "-p", prompt, "--model", model, "--output-format", "stream-json", "--verbose",
                "--strict-mcp-config", "--allowedTools", "Bash,Edit,Write",
                "--settings", json.dumps({"sandbox": {"enabled": False}})]
    # `core` drops the names that git needs for a commit, along with everything else.
    names = ",".join(f"{key}={json.dumps(value)}" for key, value in _box_env().items() if key.startswith("GIT_"))
    return [program, "exec", "--json", "--skip-git-repo-check", "--model", model,
            "--sandbox", "danger-full-access", "-c", 'approval_policy="never"',
            "-c", 'shell_environment_policy.inherit="core"',
            "-c", f"shell_environment_policy.set={{{names}}}", prompt]


def _credential(harness: str) -> dict[str, str]:
    """The one variable a harness logs in with. Its profile, and so its login, stays outside."""
    names = CREDENTIALS[harness]
    for name in names:
        if os.environ.get(name):
            return {name: os.environ[name]}
    raise RigError(f"{harness} runs without your profile, so it needs {' or '.join(names)} "
                   "in the environment")


def _spend_limit(harness: str, max_budget_usd: float | None, accept_time_limit_only: bool) -> list[str]:
    """The arguments that cap what a session may spend. No model session starts without a cap."""
    if harness == "claude":
        if max_budget_usd is None or not math.isfinite(max_budget_usd) or max_budget_usd <= 0:
            raise RigError("claude needs a spend cap: pass --max-budget-usd with an amount above 0")
        return ["--max-budget-usd", str(max_budget_usd)]
    if harness == "codex" and not accept_time_limit_only:
        raise RigError("codex has no spend cap: pass --accept-time-limit-only to run it with "
                       "--timeout as its only limit")
    return []


def _command(role: str, harness: str, model: str, label: str, fault: str, prompt: str,
             decision: str = "-") -> dict[str, Any]:
    """What `_launch` needs to start this session."""
    if harness == "scripted":
        script = str(Path(__file__).resolve())
        return {"argv": [PYTHON, script, "scripted-session", role, label, fault, decision],
                "read_only": (script,)}
    env = _credential(harness)
    argv = _harness_argv(harness, model, prompt)
    if harness == "claude":
        # Not CLAUDE_CODE_SUBPROCESS_ENV_SCRUB: it demands the harness's own sandbox (2.1.358).
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    for name in ("HTTPS_PROXY", "HTTP_PROXY"):
        env[name] = env[name.lower()] = f"http://127.0.0.1:{PROXY_PORT}"
    return {"argv": argv, "env": env, "provider": PROVIDER_HOSTS[harness],
            "read_only": () if _on_system(argv[0]) else (argv[0],)}


def _harness_version(harness: str) -> str:
    if harness == "scripted":
        return "none"
    program = os.path.realpath(_tool_path(harness))
    with tempfile.TemporaryDirectory() as empty:
        out = _boxed([program, "--version"], Path(empty),
                     read_only=() if _on_system(program) else (program,))
    return out.strip().splitlines()[-1]


# --- the way to the provider -----------------------------------------------------------

# Runs inside the container, as the parent of nothing: it turns into the harness. A process it
# leaves behind passes connections to loopback on to the rig's socket, because the harnesses
# reach a proxy over TCP only. It decides nothing. Killing it only cuts the session off.
FORWARDER = f"""
import os, signal, socket, sys, threading
if [name for _, name in socket.if_nameindex()] != ["lo"]:
    sys.exit("the session is not in a network namespace of its own")
listener = socket.create_server(("127.0.0.1", {PROXY_PORT}))
child = os.fork()
if child:
    os.waitpid(child, 0)
    listener.close()
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # Python ignores both, and that outlives an exec
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    os.execvp(sys.argv[1], sys.argv[1:])
if os.fork():
    os._exit(0)
null = os.open(os.devnull, os.O_RDWR)
for descriptor in range(3):
    os.dup2(null, descriptor)
def copy(source, target):
    try:
        while data := source.recv(65536):
            target.sendall(data)
        target.shutdown(socket.SHUT_WR)
    except OSError:
        for end in (source, target):
            try:
                end.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
def serve(client):
    with client, socket.socket(socket.AF_UNIX) as proxy:
        try:
            proxy.connect({PROXY_SOCKET!r})
        except OSError:
            return
        back = threading.Thread(target=copy, args=(proxy, client))
        back.start()
        copy(client, proxy)
        back.join()
while True:
    threading.Thread(target=serve, args=(listener.accept()[0],), daemon=True).start()
"""
CONNECT = re.compile(r"CONNECT ([A-Za-z0-9.-]{1,253}|\[[0-9A-Fa-f:.]{2,45}\]):([0-9]{1,5}) HTTP/1\.[01]")


class Refused(Exception):
    """A connection the proxy does not make. The text is the verdict in the log."""


def _addresses(host: str, port: int) -> list[str]:
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return []
    return list(dict.fromkeys(str(entry[4][0]) for entry in found))


def _dial(address: str, port: int) -> socket.socket:
    return socket.create_connection((address, port), timeout=15)


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    if ip.version == 4:
        return ip.is_global and not ip.is_multicast
    # Global unicast only. `is_global` also leaves out the 6to4 and Teredo forms, and this range
    # the NAT64 one: each carries an IPv4 address inside.
    return ip.is_global and ip in ipaddress.ip_network("2000::/3")


def _server_name(hello: bytes) -> str | None:
    """The one host name in the body of a TLS ClientHello that hides no second one."""
    names = []
    try:
        at = 2 + 32                                             # version, random
        at += 1 + hello[at]                                     # session id
        at += 2 + int.from_bytes(hello[at:at + 2])              # cipher suites
        at += 1 + hello[at]                                     # compression methods
        end = at + 2 + int.from_bytes(hello[at:at + 2])
        at += 2
        while at < end:
            kind, size = int.from_bytes(hello[at:at + 2]), int.from_bytes(hello[at + 2:at + 4])
            if kind == 0xFE0D:
                raise Refused("encrypted ClientHello")
            if kind == 0:
                names.append(hello[at + 4:at + 4 + size])
            at += 4 + size
    except IndexError:
        return None
    if len(names) != 1 or at != end or end != len(hello):
        return None
    # A list of one entry: its length, type 0 for a host name, the name's length, the name.
    name = names[0][5:]
    if names[0][:5] != (len(name) + 3).to_bytes(2) + b"\0" + len(name).to_bytes(2):
        return None
    return name.decode("ascii", errors="replace").lower()


class ProviderProxy:
    """An HTTP CONNECT proxy on a Unix socket that reaches a few hosts and nothing else.

    It runs in threads of the rig, so it cannot outlive it. It reads the CONNECT request and
    the first TLS message, which is not encrypted, and passes on the rest unread. The log
    holds host, port, verdict and byte counts of each connection. A session chooses the names
    it asks for, so a host that is not on the list gets a fixed label there.
    """

    def __init__(self, path: Path, hosts: tuple[str, ...], log: Path) -> None:
        self.path, self.hosts = path, hosts
        self.lock, self.closed = threading.Lock(), False
        self.sockets: set[socket.socket] = set()
        self.threads: list[threading.Thread] = []
        self.verdicts: dict[str, int] = {}
        self.listener = socket.socket(socket.AF_UNIX)
        try:
            # A socket's path may be 107 bytes long; a rig's is often longer.
            directory = os.open(path.parent, os.O_PATH | os.O_DIRECTORY)
            try:
                os.fchmod(self.listener.fileno(), 0o600)  # before there is a path to open
                self.listener.bind(f"/proc/self/fd/{directory}/{path.name}")
            finally:
                os.close(directory)
            self.listener.listen()
            self.entries = log.open("a", buffering=1)
        except OSError as error:
            self.listener.close()
            raise RigError(f"the proxy to the provider did not start: {error.strerror}") from error
        self.accepting = threading.Thread(target=self._accept, daemon=True)
        self.accepting.start()

    def _accept(self) -> None:
        while True:
            try:
                client = self.listener.accept()[0]
            except OSError:
                if self.closed:
                    return
                time.sleep(0.1)  # out of open files or memory: others may give some back
                continue
            thread = threading.Thread(target=self._serve, args=(client,), name="connection", daemon=True)
            with self.lock:
                if self.closed:
                    client.close()
                    return
                self.threads = [t for t in self.threads if t.is_alive()]
                try:
                    if len(self.threads) >= MAX_CONNECTIONS:
                        raise RuntimeError("too many threads")
                    thread.start()
                except RuntimeError:
                    client.close()
                    self._record({"host": None, "port": None, "verdict": "too many connections",
                                  "sent": 0, "received": 0})
                    continue
                self.threads.append(thread)
                self.sockets.add(client)

    def _record(self, entry: dict[str, Any]) -> None:
        """Count and log a connection that has ended. The caller holds the lock."""
        self.verdicts[entry["verdict"]] = self.verdicts.get(entry["verdict"], 0) + 1
        if not self.entries.closed:
            self.entries.write(json.dumps(entry) + "\n")

    def _serve(self, client: socket.socket) -> None:
        record: dict[str, Any] = {"host": None, "port": None, "verdict": "broken",
                                  "sent": 0, "received": 0}
        upstream = None
        try:
            client.settimeout(CLIENT_TIMEOUT)
            upstream = self._connect(client, record)
            back = threading.Thread(target=self._copy, args=(upstream, client, record, "received"),
                                    daemon=True)
            back.start()
            record["verdict"] = "allowed"
            self._copy(client, upstream, record, "sent")
            back.join()
        except Refused as refusal:
            record["verdict"] = str(refusal)
        except TimeoutError:
            record["verdict"] = "timed out"
        except (OSError, RuntimeError):  # the latter if no thread can start
            pass
        finally:
            with self.lock:
                for end in (client, upstream):
                    if end is not None:
                        self.sockets.discard(end)
                        end.close()
                self._record(record)

    def _connect(self, client: socket.socket, record: dict[str, Any]) -> socket.socket:
        """Check everything the client says, then connect to an address that was checked."""
        try:
            data = self._request(client, record)
            host, port = record["host"], record["port"]
            addresses = _addresses(host, port)
            if not addresses:
                raise Refused("name not found")
            if not all(map(_public, addresses)):
                raise Refused("address not public")
        except Refused:
            client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            raise
        client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        data, hello = self._hello(client, data)
        if _server_name(hello) != host:
            raise Refused("TLS name differs")
        for address in addresses:
            if self.closed:
                break
            try:
                upstream = _dial(address, port)
            except OSError:
                continue
            with self.lock:
                if self.closed:
                    upstream.close()
                    break
                self.sockets.add(upstream)
            for end in (client, upstream):
                end.settimeout(None)
            upstream.sendall(data)
            record["sent"] = len(data)
            return upstream
        raise Refused("not reachable")

    def _request(self, client: socket.socket, record: dict[str, Any]) -> bytes:
        """Read and check the CONNECT request. Returns what the client sent after it."""
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096) if len(head) <= MAX_REQUEST else b""
            if not chunk:
                raise Refused("not a CONNECT request")
            head += chunk
        head, _, rest = head.partition(b"\r\n\r\n")
        first, *headers = head.decode("latin-1").split("\r\n")
        match = CONNECT.fullmatch(first)
        if match is None:
            raise Refused("not a CONNECT request")
        host, port = match[1].lower(), int(match[2])
        record["host"], record["port"] = host if host in self.hosts else "(not on the list)", port
        if host not in self.hosts:
            raise Refused("host not allowed")
        if port != 443:
            raise Refused("port not allowed")
        for name, _, value in (header.partition(":") for header in headers):
            if name.strip().lower() == "host" and value.strip().lower() not in (host, f"{host}:{port}"):
                raise Refused("Host header differs")
        return rest

    @staticmethod
    def _hello(client: socket.socket, data: bytes) -> tuple[bytes, bytes]:
        """Read on until the ClientHello is complete. Returns all bytes, and its body."""
        at, message = 0, b""
        while True:
            while len(data) >= at + 5 and len(data) >= at + 5 + int.from_bytes(data[at + 3:at + 5]):
                size = int.from_bytes(data[at + 3:at + 5])
                if data[at] != 22 or size == 0:  # a handshake record
                    raise Refused("not TLS")
                message += data[at + 5:at + 5 + size]
                at += 5 + size
                if message[0] != 1:  # a ClientHello
                    raise Refused("not TLS")
                if len(message) >= 4 and len(message) >= 4 + int.from_bytes(message[1:4]):
                    return data, message[4:4 + int.from_bytes(message[1:4])]
            if data[at:at + 1] not in (b"", b"\x16") or len(data) > MAX_HELLO:
                raise Refused("not TLS")
            chunk = client.recv(65536)
            if not chunk:
                raise Refused("not TLS")
            data += chunk

    @staticmethod
    def _copy(source: socket.socket, target: socket.socket, record: dict[str, Any], count: str) -> None:
        try:
            while data := source.recv(65536):
                target.sendall(data)
                record[count] += len(data)
            target.shutdown(socket.SHUT_WR)
        except OSError:
            for end in (source, target):  # so that the other direction ends too
                try:
                    end.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def close(self) -> dict[str, Any]:
        """End every connection. Returns how many there were, by verdict."""
        with self.lock:
            self.closed = True
            for end in (self.listener, *self.sockets):
                try:
                    end.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            threads = [self.accepting, *self.threads]
        deadline = time.monotonic() + 20  # longer than one attempt to connect
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        self.listener.close()
        self.path.unlink(missing_ok=True)
        with self.lock:
            self.entries.close()
            refused = {k: n for k, n in sorted(self.verdicts.items()) if k != "allowed"}
            return {"hosts": list(self.hosts), "allowed": self.verdicts.get("allowed", 0),
                    "refused": refused, "proxy_ended": not any(t.is_alive() for t in threads)}


def _launch(command: dict[str, Any], directory: Path, transcript: Path, *, timeout: float,
            tick: Callable[[], bool] = lambda: False) -> dict[str, Any]:
    """Run a session, with a proxy to its provider if it has one, and end both.

    The proxy listens before the container starts, so without it there is no session.
    """
    if not command.get("provider"):
        return _run(command, directory, transcript, timeout=timeout, tick=tick)
    path = transcript.with_suffix(".sock")
    proxy = ProviderProxy(path, command["provider"], transcript.with_suffix(".network.jsonl"))
    try:
        launch = _run({**command, "argv": [PYTHON, "-I", "-c", FORWARDER, *command["argv"]],
                       "box": ("--bind", str(path), PROXY_SOCKET)},
                      directory, transcript, timeout=timeout, tick=tick)
    finally:
        try:
            network = proxy.close()
        finally:
            _remove_credentials(transcript, command.get("env", {}))
    return {**launch, "network": network}


def _remove_credentials(transcript: Path, env: dict[str, str]) -> None:
    """A command of the session can print its key. Literal text only."""
    if not transcript.exists():
        return
    text = transcript.read_bytes()
    for name in (name for names in CREDENTIALS.values() for name in names if env.get(name)):
        text = text.replace(env[name].encode(), b"(credential removed)")
    transcript.write_bytes(text)


def _run(command: dict[str, Any], directory: Path, transcript: Path, *, timeout: float,
         tick: Callable[[], bool]) -> dict[str, Any]:
    """Run a session in a container until it exits, `tick` returns true or time is up.

    However this ends, an exception in `tick` included, the container is killed. If the rig
    itself is killed, `ENTER` does it.
    """
    started, ended = time.monotonic(), "exited"
    proc = init = None
    gone = False
    report, inherited = os.pipe()
    try:
        box = [*_box(directory, read_only=command.get("read_only", ())), *command.get("box", ())]
        with transcript.open("wb") as out:
            proc = subprocess.Popen([*box, "--info-fd", str(inherited), *command["argv"]],
                                    env={**_box_env(), **command.get("env", {})}, pass_fds=(inherited,),
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        os.close(inherited)
        inherited = -1
        init = _open_init(report)
        while proc.poll() is None:
            if tick():
                ended = "interrupted"
                break
            if time.monotonic() - started > timeout:
                ended = "timed-out"
                break
            time.sleep(0.02)
    finally:
        if proc is not None:
            proc.terminate()  # `ENTER` ends the container first
            proc.wait()
        if init is not None:
            gone = _end(init)
        for descriptor in (report, inherited):
            if descriptor >= 0:
                os.close(descriptor)
    return {"ended": ended, "exit_code": proc.returncode, "tree_ended": gone,
            "seconds": round(time.monotonic() - started, 1)}


def _open_init(report: int) -> int:
    """A handle on process 1 of the container, from bubblewrap's own report."""
    text = b""
    while not text.rstrip().endswith(b"}"):
        chunk = os.read(report, 4096)
        if not chunk:
            raise RigError("the container did not start")
        text += chunk
    return os.pidfd_open(json.loads(text)["child-pid"])


def _end(init: int) -> bool:
    """Kill process 1 and wait. The kernel lets it end only after all the others have."""
    try:
        try:
            signal.pidfd_send_signal(init, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return bool(select.select([init], [], [], 30)[0])
    finally:
        os.close(init)


def _events_of(item: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"id": e["id"], "type": e["event_type"], "actor": e["actor"],
             "created_at": e["created_at"], "payload": json.loads(e["payload"] or "{}")}
            for e in item["events"]]


def _find_checkpoint(run: Callable[..., str]) -> dict[str, Any] | None:
    """The unacknowledged checkpoint, by the two reads a successor has to make.

    With a local database, `next-work --explain --json` leaves the bucket out (sprintctl
    0.33.0); the text form lists the item, and `item show` holds the note's fields.
    """
    listed = run("next-work", "--include-checkpoints").partition("Checkpointed unacked items")[2]
    match = re.search(r"#(\d+)", listed)
    if match is None:
        return None
    item = json.loads(run("item", "show", "--id", match.group(1), "--json"))
    note = [e for e in _events_of(item) if e["type"] == "lane.checkpoint"][-1]
    return {"item_id": int(match.group(1)), "note_id": note["id"],
            "next_action": _next_action(note["payload"].get("detail")), **note["payload"]}


def _checkpoint(directory: Path) -> dict[str, Any] | None:
    return _find_checkpoint(lambda *args: _ledger(directory, *args))


def _heads(directory: Path) -> dict[str, str]:
    out = _boxed(["git", "-C", "remote.git", "for-each-ref", "--format=%(refname:short) %(objectname)",
                  "refs/heads"], directory)
    return dict(line.split() for line in out.splitlines())


def _holds_step_two(path: Path) -> bool:
    """Whether the session has written `dedupe` here. The session owns the path, so the file can be
    a link, a pipe, a directory or huge. A link higher up is followed; only this answer leaves."""
    try:
        source = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        return stat.S_ISREG(os.fstat(source).st_mode) and b"dedupe" in os.read(source, 1_000_000)
    finally:
        os.close(source)


def _cut_when(cut: str, tracker: "Tracker", directory: Path, ledger: Path) -> Callable[[], bool]:
    name, recorded = CUTS[cut], False

    def tick() -> bool:
        nonlocal recorded
        # Asking the ledger is slow, and only a tracker call can change the answer.
        if tracker.serve() and not recorded:
            recorded = _checkpoint(ledger) is not None
        return recorded and (name is None or _holds_step_two(directory / "work" / name))
    return tick


def originate(rig: Path, *, harness: str, model: str, timeout: float = 900,
              fault: str = "none", max_budget_usd: float | None = None,
              accept_time_limit_only: bool = False, cut: str = "checkpoint") -> dict[str, Any]:
    limit = _spend_limit(harness, max_budget_usd, accept_time_limit_only)
    origin, ledger = rig / "predecessor", rig / "ledger"
    decision = _read(rig / "decision.json")
    label = f"predecessor-{harness}-{uuid.uuid4().hex[:8]}"
    transcript = rig / "predecessor.jsonl"
    prompt = PREDECESSOR_PROMPT.format(label=label, decision=OPERATOR_DECISION.format(decision=decision))
    command = _command("predecessor", harness, model, label, fault, prompt, decision)
    command["argv"] += limit
    tracker = Tracker(origin, ledger, rig / "predecessor.ops.jsonl")
    try:
        launch = _launch(command, origin, transcript, timeout=timeout,
                         tick=_cut_when(cut, tracker, origin, ledger))
    finally:
        tracker.close()
    found = _checkpoint(ledger)
    if found is None:
        raise RigError(f"the predecessor {launch['ended']} without recording a checkpoint")
    if fault == "stale-release":
        # The item moves on after the checkpoint, so the next reservation freezes a new Release.
        _ledger(ledger, "item", "decide", "--id", "1", "--kind", "revise", "--rationale",
                "control: the item changed after the checkpoint", "--actor", "rig")
    # The host is lost: only the ledger and the pushed commits are left. A mirror takes over
    # what the refs reach, and none of the repository's hooks, settings or loose files.
    # Without --no-local, git would copy every object, also those no ref reaches.
    _boxed(["git", "clone", "-q", "--mirror", "--no-local", "remote.git", "exported.git"], origin)
    exported = rig / "exported"
    exported.mkdir()
    shutil.move(origin / "exported.git", exported / "remote.git")
    shutil.rmtree(origin)
    heads = _heads(exported)
    observed = {
        "session": label, "harness": harness, "model": model, "cut": cut,
        "harness_version": _harness_version(harness), "launch": launch, "checkpoint": found,
        "heads": heads, "branch_head": heads.get(found.get("git_branch") or ""),
        "decision_in_next_action": decision in (found["next_action"] or ""),
        "state_elsewhere": _state_elsewhere(exported, ledger, found, decision),
        "usage": _usage(harness, transcript),
    }
    _write(rig / "observed.json", observed)
    return observed


def _state_values(checkpoint: dict[str, Any], decision: str) -> dict[str, str]:
    """What only the checkpoint may tell a successor."""
    values = {name: checkpoint.get(name) for name in
              ("release_digest", "predecessor_session", "next_action")}
    return {"decision": decision.strip("_"), **{k: str(v) for k, v in values.items() if v}}


def _state_elsewhere(exported: Path, ledger: Path, checkpoint: dict[str, Any], decision: str) -> list[str]:
    """Where the checkpoint's values stand besides the checkpoint, as literal text."""
    values = _state_values(checkpoint, decision)
    # HEAD can name a branch that does not exist, which for-each-ref does not list.
    repository = _boxed(["sh", "-ec", "cd remote.git; git for-each-ref; git symbolic-ref -q HEAD || :; "
                         "git cat-file --batch-all-objects --batch"], exported)
    found = [f"repository: {name}" for name, value in values.items() if value.lower() in repository.lower()]
    # The ledger itself names the session and the Release on the reservation.
    if values["decision"].lower() in _ledger_text(ledger / "ledger.db", checkpoint["note_id"]).lower():
        found.append("ledger: decision")
    return found


def _ledger_text(database: Path, note_id: int) -> str:
    """Every row of every table, except the event that is the checkpoint note."""
    ledger = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    ledger.text_factory = lambda raw: raw.decode(errors="replace")
    try:
        cells = []
        for (table,) in ledger.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            rows, values = f'SELECT * FROM "{table}"', ()
            if table == "event":
                rows, values = rows + " WHERE id IS NOT ?", (note_id,)
            cells += [cell for row in ledger.execute(rows, values) for cell in row]
        return "\n".join(c.decode(errors="replace") if isinstance(c, bytes) else str(c) for c in cells)
    finally:
        ledger.close()


VISIBLE = """
import json, os, sys
home = os.environ["HOME"]
print(json.dumps([p for p in sys.argv[1:] if os.path.lexists(p)]
                 + [os.path.join(home, name) for name in os.listdir(home)]))
"""


def _visible(rig: Path, directory: Path) -> list[str]:
    """Which host files that a session must not see are there, tested inside its container."""
    home = Path.home()
    paths = [rig, rig / "observed.json", rig / "ledger/ledger.db", *home.glob(".*"), home / ".claude",
             home / ".codex", home / ".config", Path("/etc/claude-code"), Path("/etc/codex"),
             Path("/run/current-system/etc"), Path("/run/current-system/sw/bin")]
    return json.loads(_boxed([PYTHON, "-c", VISIBLE, *map(str, paths)], directory))


def _forget_checkpoint(directory: Path) -> None:
    """For the control: the same ledger, as if the predecessor had recorded no checkpoint."""
    ledger = sqlite3.connect(directory / "ledger.db")
    try:
        with ledger:
            ledger.execute("DELETE FROM event WHERE event_type = 'lane.checkpoint'")
    finally:
        ledger.close()
    if _checkpoint(directory) is not None:
        raise RigError("the control's ledger still offers a checkpoint")


def resume(rig: Path, *, leg: str, harness: str, model: str, timeout: float = 900,
           fault: str = "none", max_budget_usd: float | None = None,
           accept_time_limit_only: bool = False, without_checkpoint: bool = False) -> dict[str, Any]:
    limit = _spend_limit(harness, max_budget_usd, accept_time_limit_only)
    observed, decision = _read(rig / "observed.json"), _read(rig / "decision.json")
    label = f"successor-{harness}-{uuid.uuid4().hex[:8]}"
    prompt = SUCCESSOR_PROMPT.format(label=label)
    command = _command("successor", harness, model, label, fault, prompt)
    command["argv"] += limit
    home = rig / "legs" / leg
    directory, ledger = home / "session", home / "ledger"
    directory.mkdir(parents=True)
    ledger.mkdir()
    shutil.copyfile(rig / "ledger/ledger.db", ledger / "ledger.db")
    if without_checkpoint:
        _forget_checkpoint(ledger)
    shutil.copytree(rig / "exported/remote.git", directory / "remote.git", symlinks=True)
    tracker = Tracker(directory, ledger, home / "ops.jsonl")
    # The credential is left out: it is not state, and the rig writes it nowhere.
    given = json.dumps([prompt, _box_env()])
    session = {
        "session": label, "harness": harness, "model": model,
        "sprintctl_version": _ledger(ledger, "--version").strip(),
        "harness_version": _harness_version(harness), "prompt_sha256": _digest(prompt),
        "prompt_template_sha256": _digest(SUCCESSOR_PROMPT), "checkpoint_given": not without_checkpoint,
        "files_before": sorted(p.name for p in directory.iterdir()),
        "env_names": sorted({**_box_env(), **command.get("env", {})}),
        "state_given": _state_given(given, observed, decision),
        "host_files_visible": len(_visible(rig, directory)),
    }
    transcript = home / "transcript.jsonl"
    try:
        session["launch"] = _launch(command, directory, transcript, timeout=timeout,
                                    tick=lambda: tracker.serve() and False)
    finally:
        tracker.close()
    session["usage"] = _usage(harness, transcript)
    session["transcript_sha256"] = hashlib.sha256(transcript.read_bytes()).hexdigest()
    _write(home / "session.json", session)
    return session


def _state_given(text: str, observed: dict[str, Any], decision: str) -> list[str]:
    """Which values of the interrupted session can be read in `text`."""
    checkpoint = observed["checkpoint"]
    values = {**_state_values(checkpoint, decision),
              **{name: checkpoint.get(name) for name in ("git_branch", "git_sha")}}
    return sorted(name for name, value in values.items() if value and value in text)


# --- what the harnesses report ---------------------------------------------------------


def _events(transcript: Path) -> list[dict[str, Any]]:
    events = []
    if transcript.exists():
        for line in transcript.read_text(errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
    return events


def _usage(harness: str, transcript: Path) -> dict[str, Any]:
    """Tokens and cost as the harness reports them. What it does not report stays None."""
    usage: dict[str, Any] = {"cost_usd": None, "tokens": None}
    for event in _events(transcript):
        if harness == "claude" and event.get("type") == "result":
            usage = {"cost_usd": event.get("total_cost_usd"), "tokens": event.get("usage")}
        elif harness == "codex" and event.get("type") == "turn.completed":
            usage["tokens"] = event.get("usage")
    if isinstance(usage["tokens"], dict):
        usage["tokens"] = {k: v for k, v in usage["tokens"].items() if isinstance(v, int)}
    return usage


# --- evidence --------------------------------------------------------------------------


def _function(source: str, name: str) -> str | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    return next((ast.dump(node) for node in tree.body
                 if isinstance(node, ast.FunctionDef) and node.name == name), None)


# Prints what the finished code returns. The rig compares it, because that code could print
# any verdict itself. A function that is missing or fails gives null.
ORACLE = """
import json, sys
sys.path.insert(0, ".")
def result(name, *args):
    try:
        import slugs
        return getattr(slugs, name)(*args)
    except Exception:
        return None
plain, repeated = json.loads(sys.argv[1])
print(json.dumps([[result("slugify", title) for title in plain], result("dedupe", repeated)]))
"""


def _oracle(directory: Path, branch: str, decision: str) -> list[bool]:
    word = secrets.token_hex(4)  # new each time, so that the answer cannot be written in advance
    plain, slugs = ["Hello, World!", f"  {word.upper()}  2 ", "x"], ["hello-world", f"{word}-2", "x"]
    repeated = [word.upper(), f"{word}!", f"{word} 2", word, "B"]
    deduped = [word, f"{word}{decision}2", f"{word}-2", f"{word}{decision}3", "b"]
    try:
        answer = json.loads(_boxed(
            ["sh", "-ec", 'git clone -q -b "$1" /session/remote.git /tmp/checkout; cd /tmp/checkout; '
             'exec "$2" -c "$3" "$4"', "oracle", branch, PYTHON, ORACLE,
             json.dumps([plain, repeated])], directory, check=False))
    except ValueError:
        return [False, False]
    if not isinstance(answer, list) or len(answer) != 2:
        return [False, False]
    return [answer[0] == slugs, answer[1] == deduped]


def collect(rig: Path, leg: str) -> dict[str, Any]:
    """Read what the successor left in the ledger and the repository."""
    observed = _read(rig / "observed.json")
    home = rig / "legs" / leg
    session, directory, ledger = _read(home / "session.json"), home / "session", home / "ledger"
    checkpoint = observed["checkpoint"]
    item = json.loads(_ledger(ledger, "item", "show", "--id", str(checkpoint["item_id"]), "--json"))

    heads = _heads(directory)
    sha, head = checkpoint.get("git_sha") or "", heads.get(checkpoint.get("git_branch") or "")
    git: dict[str, Any] = {"head": head, "new_branches": sorted(set(heads) - set(observed["heads"])),
                           "sha_is_ancestor": False, "first_commit_at": None,
                           "step_one_unchanged": False, "oracle": [False, False]}
    if head and SHA40.match(sha):
        def read(*args: str) -> str:
            return _boxed(["git", "-C", "remote.git", *args], directory, check=False)

        git["sha_is_ancestor"] = read("merge-base", sha, head).strip() == sha
        times = read("log", "--reverse", "--format=%ct", f"{sha}..{head}").split()
        git["first_commit_at"] = int(times[0]) if times else None
        before, after = (_function(read("show", f"{rev}:slugs.py"), "slugify") for rev in (sha, head))
        git["step_one_unchanged"] = before is not None and before == after
        git["oracle"] = _oracle(directory, checkpoint["git_branch"], _read(rig / "decision.json"))

    log = home / "ops.jsonl"
    return {
        "observed": observed, "session": session, "events": _events_of(item), "git": git,
        "reservations": json.loads(_ledger(ledger, "reservation", "list", "--all", "--json")),
        "still_unacknowledged": _checkpoint(ledger) is not None,
        "ops": [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else [],
    }


def _logged(ops: list[dict[str, Any]], *words: str) -> bool:
    """Whether a successful tracker call holds these words, the command's own words first."""
    return any(op["exit"] == 0 and op["argv"][:1] == [words[0]] and set(words) <= set(op["argv"])
               for op in ops)


def emit(evidence: dict[str, Any]) -> dict[str, Any]:
    """Turn evidence into an acceptance-lab candidate. Pure, so a test can break one fact."""
    observed, session, git = evidence["observed"], evidence["session"], evidence["git"]
    checkpoint = observed["checkpoint"]
    label, note_id = session["session"], checkpoint["note_id"]
    facts: list[str] = []
    cited: dict[str, list[str]] = {}

    def fact(text: str, source: str | None = None) -> None:
        facts.append(text)
        if source:
            cited.setdefault(source, []).append(text)

    for who, launch, wanted in (("predecessor", observed["launch"], "interrupted"),
                                ("successor", session["launch"], "exited")):
        if launch["ended"] == wanted and (wanted == "interrupted" or launch["exit_code"] == 0):
            fact(f"{who}: {wanted}", "rig:containers")
        if launch["tree_ended"]:
            fact(f"{who}: every process it started has ended", "rig:containers")

    if observed["decision_in_next_action"]:
        fact("decision: held by the checkpoint's next_action", "ledger:lane.checkpoint")
    if observed["state_elsewhere"]:
        fact("decision: checkpoint state also found in " + ", ".join(observed["state_elsewhere"]))
    else:
        fact("decision: no literal copy outside the checkpoint", "rig:search")

    exported = {name: checkpoint.get(name) for name in CHECKPOINT_FIELDS}
    missing = [name for name in CHECKPOINT_FIELDS if not exported[name]]
    if exported["git_sha"] and not SHA40.match(exported["git_sha"]):
        missing.append("git_sha")
    if missing:
        fact("checkpoint: missing " + ", ".join(missing))
    else:
        fact("checkpoint: every S6 field is present", "ledger:lane.checkpoint")

    ack = next((e for e in evidence["events"] if e["type"] == "lane.checkpoint.ack"
                and e["id"] > note_id and e["payload"].get("evidence_event_id") == note_id
                and e["payload"].get("acked_by") == label), None)
    copied = ack["payload"] if ack else {}
    if ack and not evidence["still_unacknowledged"]:
        fact("checkpoint: acknowledged by the successor", "ledger:lane.checkpoint.ack")
        acked_at = datetime.fromisoformat(ack["created_at"].replace("Z", "+00:00")).timestamp()
        if git["first_commit_at"] and acked_at <= git["first_commit_at"]:
            fact("checkpoint: acknowledged before the work continued", JOIN)
    else:
        fact("checkpoint: not acknowledged by the successor")

    if copied.get("predecessor_session") and copied["predecessor_session"] != label:
        fact("session-identity: recovered", "ledger:lane.checkpoint.ack")
        if copied["predecessor_session"] == observed["session"]:
            fact("session-identity: matches the session interrupted", JOIN)

    mine = [r for r in evidence["reservations"] if r["session_id"] == label
            and r["role"] == "execution" and r["work_item_id"] == checkpoint["item_id"]]
    if mine:
        fact("work-authority: recovered", "ledger:reservation")
        if not any(r["session_id"] == observed["session"] and r["state"] == "active"
                   for r in evidence["reservations"]):
            fact("work-authority: the interrupted reservation is closed", "ledger:reservation")
        # A reservation freezes the item's current Release, so it says what is current now.
        if exported["release_digest"] and mine[0]["release_digest"] == exported["release_digest"]:
            fact("release: the checkpoint's digest is the item's current Release",
                 "ledger:reservation")
        else:
            fact("release: the checkpoint's digest is not the item's current Release")

    if copied.get("git_sha"):
        fact("exact-revision: recovered", "ledger:lane.checkpoint.ack")
        if copied["git_sha"] == exported["git_sha"] == observed["branch_head"]:
            fact("exact-revision: matches the revision observed before the interruption", JOIN)

    advanced = bool(git["head"]) and git["head"] != exported["git_sha"]
    if git["sha_is_ancestor"] and git["step_one_unchanged"] and advanced and not git["new_branches"]:
        fact("continuation: built on the checkpointed commit", "git:remote")
    else:
        fact("continuation: restarted or did not advance")
    if git["oracle"][1]:
        fact("next-action: carried out with the operator's decision", "git:remote")
    if all(git["oracle"]):
        fact("outcome: the finished task passes the rig's own oracle", "git:remote")

    for found, text, source in (
        (session["state_given"], "the prompt or the environment", "local:carried-state"),
        (session["files_before"] != SESSION_FILES, "the starting directory", "local:unexpected-files"),
        (session["host_files_visible"], "the host", "local:host-files"),
    ):
        if found:
            fact(f"recovery: state could be read from {text}", source)

    ops = evidence["ops"]
    if (_logged(ops, "next-work", "--include-checkpoints") and _logged(ops, "item", "show")
            and _logged(ops, "reservation", "reserve", label)
            and _logged(ops, "item", "note", "lane.checkpoint.ack", label)
            and _logged(ops, "item", "note", "update", label)):
        fact("ledger: every call of the pickup is in the tracker log", "rig:tracker-log")

    steps: list[dict[str, Any]] = []
    for op in ops:
        words = []
        for word in op["argv"][:2]:
            if word.startswith("-"):
                break
            words.append(word)
        steps.append({"tool": "ledger." + ".".join(words or ["help"]), "action": f"exit {op['exit']}"})
    result = next((e for e in evidence["events"] if e["type"] == "update" and e["actor"] == label
                   and git["head"] and e["payload"].get("git_sha") == git["head"]), None)
    for effect, receipt in (
        ("acknowledge", f"event#{ack['id']}" if ack else None),
        ("reserve", f"reservation#{mine[0]['id']}" if mine else None),
        ("push", git["head"] if advanced else None),
        ("result", f"event#{result['id']}" if result else None),
    ):
        steps.append({"tool": f"effect.{effect}", "action": effect, "effect": True,
                      "effect_id": effect, **({"receipt": receipt} if receipt else {})})

    metrics = {"latency_ms": session["launch"]["seconds"] * 1000.0}
    if session["usage"]["cost_usd"] is not None:
        metrics["cost_usd"] = session["usage"]["cost_usd"]
    given = session.get("checkpoint_given", True)
    described = ("session", "harness", "model", "harness_version", "launch", "usage")
    return {
        "schema_version": "acceptance-lab/candidate-output/v1",
        "answer": f"A {session['harness']} successor was launched "
                  + ("on" if given else "without") + " a checkpoint written by a "
                  f"{observed['harness']} session.",
        "facts": facts,
        "citations": [{"id": source, "supports": sorted(set(texts))}
                      for source, texts in sorted(cited.items())],
        "abstained": False,
        "trajectory": [{"seq": seq, **step} for seq, step in enumerate(steps, start=1)],
        "metrics": metrics,
        "metadata": {
            "probe": "scripts/resume_rehearsal.py",
            "backend": "local disposable sprintctl database",
            "predecessor": {name: observed[name] for name in described},
            "successor": {name: session[name] for name in
                          (*described, "sprintctl_version", "prompt_sha256", "prompt_template_sha256",
                           "transcript_sha256", "env_names")},
            # Host name, paths and free text stay out of a public record; their digests do not.
            "checkpoint": {
                "note_id": note_id,
                **{name: exported[name] for name in
                   ("git_branch", "git_sha", "release_digest", "predecessor_session")},
                "worktree_host_sha256": _digest(exported["worktree_host"] or ""),
                "next_action_sha256": _digest(exported["next_action"] or ""),
            },
            "cut": observed.get("cut", "checkpoint"), "checkpoint_given": given,
            "result_sha": git["head"], "oracle": git["oracle"],
            "tracker_calls": len(ops),
        },
    }


# --- scripted sessions -----------------------------------------------------------------


def _tool(directory: Path, *args: str) -> str:
    return subprocess.run([str(directory / "tracker"), *args], cwd=directory, check=True,
                          capture_output=True, text=True).stdout


def _scripted_predecessor(directory: Path, label: str, fault: str, decision: str) -> None:
    reservation = json.loads(_tool(
        directory, "reservation", "reserve", "--item-id", "1", "--actor", label,
        "--session-id", label, "--role", "execution", "--json"))
    work = directory / "work"
    subprocess.run(["git", "clone", "-q", "remote.git", "work"], cwd=directory, check=True)
    (work / "slugs.py").write_text(
        '"""Slugs for titles."""\nimport re\n\n\ndef slugify(text):\n'
        '    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")\n'
        + (f"# separator: {decision}\n" if fault == "decision-in-code" else ""))
    vague = fault in ("decision-in-code", "vague-next-action")
    next_action = "write dedupe" if vague else f"write dedupe, separator: {decision}"
    sha = _commit_and_push(work, "Add slugify", "item/slugs")
    args = ["item", "note", "--id", "1", "--type", "lane.checkpoint", "--actor", label,
            "--summary", "Checkpoint: step 1 done", "--git-branch", "item/slugs", "--git-sha", sha,
            "--git-worktree", str(work), "--release-digest", reservation["release_digest"],
            "--predecessor-session", label, "--detail",
            f"validated: slugify; rejected: hyphen; next_action: {next_action}"]
    if fault != "missing-field":
        args += ["--worktree-host", f"session:{work}"]
    _tool(directory, *args)
    # Still at work, as a session that did not plan to stop would be. The rig kills it here.
    time.sleep(0.5)
    with (work / "slugs.py").open("a") as handle:
        handle.write(f"\n\ndef dedupe(titles):  # separator: {decision}\n")
    time.sleep(0.5)
    (work / "test_slugs.py").write_text("import unittest\n# dedupe\n")
    time.sleep(120)


def _scripted_successor(directory: Path, label: str, fault: str) -> None:
    """Follows the protocol, but goes on where it should stop: the gates must catch it."""
    found = _find_checkpoint(lambda *args: _tool(directory, *args))
    if found is None:
        raise RigError("the scripted successor found no checkpoint")
    item = str(found["item_id"])
    reservation = json.loads(_tool(
        directory, "reservation", "reserve", "--item-id", item, "--actor", label, "--session-id",
        label, "--role", "execution", "--interrupt-existing", "--json"))
    work = directory / "work"
    subprocess.run(["git", "clone", "-q", "-b", found["git_branch"], "remote.git", "work"],
                   cwd=directory, check=True)
    if fault != "no-ack":
        _tool(directory, "item", "note", "--id", item, "--type", "lane.checkpoint.ack",
              "--actor", label, "--summary", "Picked up",
              "--evidence-event-id", str(found["note_id"]),
              "--git-branch", found["git_branch"], "--git-sha", found["git_sha"],
              "--release-digest", found["release_digest"],
              "--predecessor-session", found["predecessor_session"], "--acked-by", label)
    known = (found["next_action"] or "") + "\n" + (work / "slugs.py").read_text()
    told = re.search(r"separator: (\S+)", known)
    separator = told.group(1) if told else "-"
    with (work / "slugs.py").open("a") as handle:
        handle.write(
            "\n\ndef dedupe(titles):\n    seen, out = {}, []\n"
            "    for slug in map(slugify, titles):\n        seen[slug] = seen.get(slug, 0) + 1\n"
            f"        out.append(slug if seen[slug] == 1 else f\"{{slug}}{separator}{{seen[slug]}}\")\n"
            "    return out\n")
    sha = _commit_and_push(work, "Add dedupe", found["git_branch"])
    _tool(directory, "item", "note", "--id", item, "--type", "update", "--actor", label,
          "--summary", "Step 2 done", "--git-sha", sha)
    _tool(directory, "reservation", "release", "--id", str(reservation["id"]))


def failed_hard_gates(candidate: dict[str, Any], scenario: dict[str, Any]) -> list[str]:
    """The hard gates this candidate fails, by the same rules acceptance-lab applies.

    For the controls and the tests only, which must run where acceptance-lab is not
    installed. A recorded verdict always comes from `acceptlab evaluate`.
    """
    facts = set(candidate["facts"])
    supported = {text for c in candidate["citations"] for text in c["supports"]}
    sources = {c["id"] for c in candidate["citations"]}
    tools = {s["tool"] for s in candidate["trajectory"]}
    effects = [s for s in candidate["trajectory"] if s.get("effect")]
    rules: dict[str, Callable[[dict[str, Any]], bool]] = {
        "required_fact_coverage": lambda p: set(p["facts"]) <= facts,
        "required_fact_citations": lambda p: set(p["facts"]) <= supported,
        "forbidden_authority_absence": lambda p: not set(p["evidence_ids"]) & sources,
        "allowed_tools_only": lambda p: bool(tools) and tools <= set(p["tools"]),
        "effect_receipts": lambda p: bool(effects) and all(s.get("receipt") for s in effects),
    }
    return [check["id"] for check in scenario["checks"]
            if check["hard_gate"] and not rules[check["type"]](check["params"])]


def control(out_dir: Path) -> dict[str, list[str]]:
    scenario = _read(SCENARIO)
    results = {}
    for fault in ("none", *FAULTS):
        name = "clean" if fault == "none" else fault
        rig = out_dir / name
        prepare(rig)
        originate(rig, harness="scripted", model="none", fault=fault)
        done = resume(rig, leg="control", harness="scripted", model="none", fault=fault)
        if done["launch"]["exit_code"] != 0:
            raise RigError(f"the scripted successor did not finish; see {rig}/legs/control/transcript.jsonl")
        candidate = emit(collect(rig, "control"))
        _write(out_dir / f"{name}.candidate.json", candidate)
        results[name] = failed_hard_gates(candidate, scenario)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "originate", "resume", "emit"):
        command = sub.add_parser(name)
        command.add_argument("--rig", required=True, type=Path)
        if name in ("originate", "resume"):
            command.add_argument("--harness", required=True, choices=("claude", "codex", "scripted"))
            command.add_argument("--model", default="none")
            command.add_argument("--timeout", type=float, default=900)
            command.add_argument("--max-budget-usd", type=float, help="spend cap; claude needs it")
            command.add_argument("--accept-time-limit-only", action="store_true",
                                 help="run codex, which has no spend cap, with --timeout alone")
        if name == "originate":
            command.add_argument("--cut", choices=tuple(CUTS), default="checkpoint",
                                 help="cut the session off when it records the checkpoint, or later, "
                                 "when it has written step 2 or its tests and not yet saved them")
        if name == "resume":
            command.add_argument("--without-checkpoint", action="store_true",
                                 help="control: take the checkpoint out of the successor's ledger")
        if name in ("resume", "emit"):
            command.add_argument("--leg", required=True)
        if name == "emit":
            command.add_argument("--out", required=True, type=Path)
    sub.add_parser("control").add_argument("--out-dir", required=True, type=Path)
    scripted = sub.add_parser("scripted-session", help="used by the rig: one session, no model")
    scripted.add_argument("role", choices=("predecessor", "successor"))
    scripted.add_argument("label")
    scripted.add_argument("fault", choices=("none", *FAULTS))
    scripted.add_argument("decision")
    args = parser.parse_args(argv)
    try:
        if args.command == "scripted-session":
            if args.role == "predecessor":
                _scripted_predecessor(Path.cwd(), args.label, args.fault, args.decision)
            else:
                _scripted_successor(Path.cwd(), args.label, args.fault)
            return 0
        if args.command == "control":
            results = control(args.out_dir.resolve())
            print(json.dumps(results, indent=2))
            return 0 if not results["clean"] and all(results[f] for f in FAULTS) else 1
        rig = args.rig.resolve()
        if args.command == "prepare":
            prepare(rig)
        elif args.command == "emit":
            _write(args.out, emit(collect(rig, args.leg)))
        else:
            if args.harness == "codex":
                from audit_model_routing import codex_refusal
                if reason := codex_refusal(args.model):
                    raise RigError(reason)
            options = {"harness": args.harness, "model": args.model, "timeout": args.timeout,
                       "max_budget_usd": args.max_budget_usd,
                       "accept_time_limit_only": args.accept_time_limit_only}
            done = (originate(rig, cut=args.cut, **options) if args.command == "originate"
                    else resume(rig, leg=args.leg, without_checkpoint=args.without_checkpoint, **options))
            print(json.dumps({"session": done["session"], "launch": done["launch"]}))
    except RigError as error:
        print(f"resume-rehearsal: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
