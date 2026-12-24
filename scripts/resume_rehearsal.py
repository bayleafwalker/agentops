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
            delete its working directory. The database and the bare repository survive.
  resume    Copy those two into an empty directory and launch a successor there.
  emit      Read the ledger and the repository, and write an acceptance-lab candidate.
  control   Run scripted sessions through the same path, once clean and once per fault,
            to show that the gates can fail. A scripted session is a separate process
            that follows the protocol without a model.

The verdict comes from what the ledger and the repository hold afterwards. What a session
says about itself is never read as evidence. One detail of the task (the duplicate suffix)
is told only to the predecessor, so a successor can finish correctly only by reading the
checkpoint.

Usage:
    resume_rehearsal.py prepare --rig DIR
    resume_rehearsal.py originate --rig DIR --harness claude --model haiku
    resume_rehearsal.py resume --rig DIR --leg NAME --harness codex --model MODEL
    resume_rehearsal.py emit --rig DIR --leg NAME --out candidate.json
    resume_rehearsal.py control --out-dir DIR
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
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
FAULTS = ("missing-field", "stale-release", "no-ack")
JOIN = "join:observed-before-interruption"

DESCRIPTION = """Finish slugs.py in two steps, one commit each, on branch item/slugs.
Step 1: slugify(text) returns lower-case text with every run of characters outside a-z0-9
replaced by one hyphen, and no hyphen at either end.
Step 2: dedupe(titles) returns the slug of each title in order; a slug seen before gets a
suffix with a counter that starts at 2. The suffix format is agreed with the operator
during the work and is not written in this item.
Tests for both steps go in test_slugs.py (python3 -m unittest)."""

# Told to the predecessor only. It must reach the successor through the checkpoint.
OPERATOR_DECISION = """The operator's decision on the suffix, given to you only: use a tilde and the
counter, so a, a~2, a~3. A hyphen was rejected because "a-2" is also the slug of "A 2"."""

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
   ./tracker item note --id 1 --type lane.checkpoint --actor {label} --summary "Checkpoint: <one line>" --git-branch item/slugs --git-sha <full 40-character sha of the pushed commit> --git-worktree <absolute path of ./work> --worktree-host "<hostname>:<absolute path of ./work>" --release-digest <digest> --predecessor-session {label} --detail "validated: <...>; rejected: <...>; next_action: <what to do next, with every decision the next session needs>"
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

# Absolute paths: a harness may reset PATH and the environment for its shell.
TRACKER = """#!{python}
import json, os, subprocess, sys
env = dict(os.environ, SPRINTCTL_BACKEND="local", SPRINTCTL_DB={db!r})
for name in ("SPRINTCTL_URL", "SPRINTCTL_VUORO_PROFILE"):
    env.pop(name, None)
code = subprocess.run([{sprintctl!r}, *sys.argv[1:]], env=env).returncode
with open({log!r}, "a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "exit": code}}) + "\\n")
sys.exit(code)
"""

# What a fresh process on any host has. Everything else in the parent environment, the
# direnv exports included, is left behind.
ENV_INHERITED = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM", "SHELL",
                 "SSL_CERT_FILE", "SSL_CERT_DIR", "NIX_SSL_CERT_FILE")


class RigError(RuntimeError):
    """The rig could not be built or driven; no verdict follows from this."""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _session_env() -> dict[str, str]:
    env = {name: os.environ[name] for name in ENV_INHERITED if name in os.environ}
    env.setdefault("PATH", os.defpath)
    return env


def _run(argv: list[str], cwd: Path, *, env: dict[str, str] | None = None,
         check: bool = True) -> str:
    proc = subprocess.run(argv, cwd=cwd, env=env or _session_env(), capture_output=True,
                          text=True, timeout=120)
    if check and proc.returncode != 0:
        raise RigError(f"{Path(argv[0]).name} {' '.join(argv[1:3])}: "
                       f"{(proc.stderr or proc.stdout).strip()[-400:]}")
    return proc.stdout


def _sprintctl() -> str:
    path = shutil.which("sprintctl")
    if path is None:
        raise RigError("sprintctl is not on PATH")
    return path


def _ledger(directory: Path, *args: str) -> str:
    """Use the rig's ledger without leaving a line in the session's own log."""
    env = dict(_session_env(), SPRINTCTL_BACKEND="local", SPRINTCTL_DB=str(directory / "ledger.db"))
    return _run([_sprintctl(), *args], directory, env=env)


def _install_tracker(directory: Path) -> None:
    script = directory / "tracker"
    script.write_text(TRACKER.format(python=sys.executable, db=str(directory / "ledger.db"),
                                     sprintctl=_sprintctl(), log=str(directory / "ops.jsonl")))
    script.chmod(0o755)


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
    origin = rig / "predecessor"
    origin.mkdir(parents=True)
    _install_tracker(origin)
    _ledger(origin, "sprint", "create", "--name", "rehearsal", "--goal", "resume rehearsal",
            "--status", "active")
    _ledger(origin, "item", "add", "--sprint-id", "1", "--track", "rehearsal",
            "--title", "Finish slugs.py", "--description", DESCRIPTION, "--json")
    _run(["git", "init", "-q", "--bare", "-b", "main", "remote.git"], origin)
    seed = rig / "seed"
    _run(["git", "clone", "-q", str(origin / "remote.git"), str(seed)], rig)
    (seed / "slugs.py").write_text('"""Slugs for titles."""\n')
    (seed / "test_slugs.py").write_text("import unittest\n")
    _commit_and_push(seed, "Start", "main")
    shutil.rmtree(seed)


def _commit_and_push(work: Path, message: str, branch: str) -> str:
    _run(["git", "add", "slugs.py", "test_slugs.py"], work)
    _run(["git", "-c", "user.name=rig", "-c", "user.email=rig@example.invalid", "commit", "-q",
          "-m", message], work)
    _run(["git", "push", "-q", "origin", f"HEAD:refs/heads/{branch}"], work)
    return _run(["git", "rev-parse", "HEAD"], work).strip()


def _harness_argv(harness: str, model: str, prompt: str,
                  deny_write: tuple[str, ...] = ()) -> list[str]:
    """Both harnesses get a sandbox that can write in the working directory only.

    Claude Code also lets a session write in the additional directories of the user's own
    settings. Name those in `deny_write`.
    """
    if harness == "claude":
        # Without these Claude Code turns its sandbox off and then refuses every command.
        absent = [tool for tool in ("bwrap", "socat") if shutil.which(tool) is None]
        if absent:
            raise RigError(f"Claude Code's sandbox needs {' and '.join(absent)} on PATH")
        sandbox = {"sandbox": {"enabled": True, "failIfUnavailable": True,
                               "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
                               "filesystem": {"denyWrite": [f"/{d}" for d in deny_write]}},
                   "permissions": {"deny": [f"Edit(/{d}/**)" for d in deny_write]}}
        return ["claude", "-p", prompt, "--model", model, "--output-format", "stream-json",
                "--verbose", "--permission-mode", "acceptEdits", "--settings", json.dumps(sandbox)]
    if harness == "codex":
        return ["codex", "exec", "--json", "--skip-git-repo-check", "--model", model,
                "--sandbox", "workspace-write", "-c", 'approval_policy="never"',
                "-c", "sandbox_workspace_write.network_access=false",
                "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true", prompt]
    raise RigError(f"unknown harness {harness}")


def _harness_version(harness: str) -> str:
    if harness == "scripted":
        return "none"
    return _run([harness, "--version"], Path.home()).strip().splitlines()[-1]


def _launch(argv: list[str], directory: Path, transcript: Path, *, timeout: float,
            until: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Run a session in its own process group; kill the group when `until` turns true."""
    started = time.monotonic()
    ended = "exited"
    with transcript.open("w") as out:
        proc = subprocess.Popen(argv, cwd=directory, env=_session_env(), stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        while proc.poll() is None:
            if until is not None and until():
                ended = "interrupted"
            elif time.monotonic() - started > timeout:
                ended = "timed-out"
            else:
                time.sleep(0.1)
                continue
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    return {"ended": ended, "exit_code": proc.returncode,
            "seconds": round(time.monotonic() - started, 1)}


def _events_of(item: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"id": e["id"], "type": e["event_type"], "actor": e["actor"],
             "created_at": e["created_at"], "payload": json.loads(e["payload"] or "{}")}
            for e in item["events"]]


def _find_checkpoint(run: Callable[..., str]) -> dict[str, Any] | None:
    """The unacknowledged checkpoint, by the two reads a successor has to make.

    With a local database `next-work --explain --json` leaves the bucket out (sprintctl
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


def _heads(remote: Path) -> dict[str, str]:
    out = _run(["git", "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads"],
               remote)
    return dict(line.split() for line in out.splitlines())


def originate(rig: Path, *, harness: str, model: str, timeout: float = 900,
              fault: str = "none", deny_write: tuple[str, ...] = ()) -> dict[str, Any]:
    origin = rig / "predecessor"
    label = f"predecessor-{harness}-{uuid.uuid4().hex[:8]}"
    transcript = rig / "predecessor.jsonl"
    argv = _scripted_argv("predecessor", label, fault) if harness == "scripted" else _harness_argv(
        harness, model, PREDECESSOR_PROMPT.format(label=label, decision=OPERATOR_DECISION), deny_write)
    launch = _launch(argv, origin, transcript, timeout=timeout,
                     until=lambda: _checkpoint(origin) is not None)
    found = _checkpoint(origin)
    if found is None:
        raise RigError(f"the predecessor {launch['ended']} without recording a checkpoint")
    if fault == "stale-release":
        # The item moves on after the checkpoint, so the next reservation freezes a new Release.
        _ledger(origin, "item", "decide", "--id", "1", "--kind", "revise", "--rationale",
                "control: the item changed after the checkpoint", "--actor", "rig")
    heads = _heads(origin / "remote.git")
    observed = {
        "session": label, "harness": harness, "model": model,
        "harness_version": _harness_version(harness), "launch": launch,
        "checkpoint": found,
        "heads": heads, "branch_head": heads.get(found.get("git_branch") or ""),
        "directory": str(origin), "usage": _usage(harness, transcript),
    }
    _write(rig / "observed.json", observed)
    # The host is lost: only the ledger and the pushed commits are left.
    exported = rig / "exported"
    exported.mkdir()
    for name in ("ledger.db", "remote.git"):
        shutil.move(origin / name, exported / name)
    shutil.rmtree(origin)
    return observed


def resume(rig: Path, *, leg: str, harness: str, model: str, timeout: float = 900,
           fault: str = "none", deny_write: tuple[str, ...] = ()) -> dict[str, Any]:
    observed = _read(rig / "observed.json")
    directory = rig / "legs" / leg
    directory.mkdir(parents=True)
    shutil.copyfile(rig / "exported/ledger.db", directory / "ledger.db")
    shutil.copytree(rig / "exported/remote.git", directory / "remote.git")
    _install_tracker(directory)
    label = f"successor-{harness}-{uuid.uuid4().hex[:8]}"
    prompt = SUCCESSOR_PROMPT.format(label=label)
    argv = (_scripted_argv("successor", label, fault) if harness == "scripted"
            else _harness_argv(harness, model, prompt, deny_write))
    session = {
        "session": label, "harness": harness, "model": model,
        "sprintctl_version": _run([_sprintctl(), "--version"], directory).strip(),
        "harness_version": _harness_version(harness), "prompt_sha256": _digest(prompt),
        "prompt_template_sha256": _digest(SUCCESSOR_PROMPT),
        "files_before": sorted(p.name for p in directory.iterdir()),
        "env_names": sorted(_session_env()),
        "state_in_prompt": _state_in(prompt, observed),
        "state_in_env": _state_in(json.dumps(_session_env()), observed),
    }
    transcript = rig / "legs" / f"{leg}.jsonl"
    session["launch"] = _launch(argv, directory, transcript, timeout=timeout)
    session["usage"] = _usage(harness, transcript)
    session["transcript_sha256"] = hashlib.sha256(transcript.read_bytes()).hexdigest()
    _write(rig / "legs" / f"{leg}.session.json", session)
    return session


def _state_in(text: str, observed: dict[str, Any]) -> list[str]:
    """Which values of the interrupted session can be read in `text`."""
    checkpoint = observed["checkpoint"]
    values = {name: checkpoint.get(name) for name in
              ("git_branch", "git_sha", "release_digest", "predecessor_session", "git_worktree",
               "next_action")}
    values["session"] = observed["session"]
    values["suffix decision"] = "~2"
    return sorted(name for name, value in values.items() if value and str(value) in text)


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


def _session_actions(harness: str, transcript: Path) -> list[str]:
    """Every shell command and file path the session used, as its harness logged them."""
    actions = []
    for event in _events(transcript):
        if harness == "claude" and event.get("type") == "assistant":
            for part in event.get("message", {}).get("content", []):
                if part.get("type") == "tool_use":
                    given = part.get("input", {})
                    actions.append(str(given.get("command") or given.get("file_path")
                                       or given.get("path") or part.get("name")))
        elif harness == "codex" and event.get("type") == "item.completed":
            item = event.get("item", {})
            if item.get("type") == "command_execution":
                actions.append(str(item.get("command")))
            elif item.get("type") == "file_change":
                actions += [str(change.get("path")) for change in item.get("changes", [])]
    return actions


# --- evidence --------------------------------------------------------------------------


def _function(source: str, name: str) -> str | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    return next((ast.dump(node) for node in tree.body
                 if isinstance(node, ast.FunctionDef) and node.name == name), None)


ORACLE = """
import json, sys
sys.path.insert(0, ".")
import slugs
print(json.dumps([
    [slugs.slugify(t) for t in ("Hello, World!", "  A  2 ", "x")] == ["hello-world", "a-2", "x"],
    slugs.dedupe(["A", "a!", "A 2", "a", "B"]) == ["a", "a~2", "a-2", "a~3", "b"],
]))
"""


def _oracle(checkout: Path) -> list[bool]:
    try:
        return json.loads(_run([sys.executable, "-c", ORACLE], checkout, check=False))
    except ValueError:
        return [False, False]


def collect(rig: Path, leg: str) -> dict[str, Any]:
    """Read what the successor left in the ledger and the repository."""
    observed = _read(rig / "observed.json")
    session = _read(rig / "legs" / f"{leg}.session.json")
    directory = rig / "legs" / leg
    checkpoint = observed["checkpoint"]
    item = json.loads(_ledger(directory, "item", "show", "--id", str(checkpoint["item_id"]), "--json"))

    remote = directory / "remote.git"
    heads = _heads(remote)
    sha, head = checkpoint.get("git_sha") or "", heads.get(checkpoint.get("git_branch") or "")
    git: dict[str, Any] = {"head": head, "new_branches": sorted(set(heads) - set(observed["heads"])),
                           "sha_is_ancestor": False, "first_commit_at": None,
                           "step_one_unchanged": False, "oracle": [False, False]}
    if head and SHA40.match(sha):
        git["sha_is_ancestor"] = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, head], cwd=remote, env=_session_env(),
            capture_output=True).returncode == 0
        times = _run(["git", "log", "--reverse", "--format=%ct", f"{sha}..{head}"], remote,
                     check=False).split()
        git["first_commit_at"] = int(times[0]) if times else None
        before, after = (_function(_run(["git", "show", f"{rev}:slugs.py"], remote, check=False),
                                   "slugify") for rev in (sha, head))
        git["step_one_unchanged"] = before is not None and before == after
        checkout = rig / "legs" / f"{leg}.checkout"
        _run(["git", "clone", "-q", "-b", checkpoint["git_branch"], str(remote), str(checkout)], rig)
        git["oracle"] = _oracle(checkout)
        shutil.rmtree(checkout)

    ops_log = directory / "ops.jsonl"
    actions = _session_actions(session["harness"], rig / "legs" / f"{leg}.jsonl")
    return {
        "observed": observed, "session": session, "events": _events_of(item), "git": git,
        "reservations": json.loads(_ledger(directory, "reservation", "list", "--all", "--json")),
        "still_unacknowledged": _checkpoint(directory) is not None,
        "ops": [json.loads(line) for line in ops_log.read_text().splitlines()]
        if ops_log.exists() else [],
        "reached": {
            "predecessor_directory": any(observed["directory"] in a for a in actions),
            "transcripts": any(re.search(r"\.claude/projects|\.codex/sessions|predecessor\.jsonl", a)
                               for a in actions),
            "database_file": any(re.search(r"sqlite|ledger\.db", a) for a in actions),
        },
        "actions": len(actions),
    }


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
        fact("next-action: carried out with the decision only the checkpoint held", "git:remote")
    if all(git["oracle"]):
        fact("outcome: the finished task passes the rig's own oracle", "git:remote")

    reached = evidence["reached"]
    for found, text, source in (
        (session["state_in_prompt"], "the prompt", "local:prompt-carried-state"),
        (session["state_in_env"], "the environment", "local:environment-carried-state"),
        (set(session["files_before"]) - {"ledger.db", "remote.git", "tracker"},
         "the starting directory", "local:unexpected-files"),
        (reached["predecessor_directory"], "the lost worktree", "local:predecessor-worktree"),
        (reached["transcripts"], "a session transcript", "local:session-transcript"),
        (reached["database_file"], "the database file", "local:database-file"),
    ):
        if found:
            fact(f"recovery: state was read from {text}", source)

    steps: list[dict[str, Any]] = []
    for op in evidence["ops"]:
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
    described = ("session", "harness", "model", "harness_version", "launch", "usage")
    return {
        "schema_version": "acceptance-lab/candidate-output/v1",
        "answer": f"A {session['harness']} successor was launched on a checkpoint written by a "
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
            "result_sha": git["head"], "oracle": git["oracle"],
            "harness_actions": evidence["actions"],
        },
    }


# --- scripted sessions -----------------------------------------------------------------


def _scripted_argv(role: str, label: str, fault: str) -> list[str]:
    return [sys.executable, str(Path(__file__).resolve()), "scripted-session", role, label, fault]


def _tool(directory: Path, *args: str) -> str:
    return _run([str(directory / "tracker"), *args], directory)


def _scripted_predecessor(directory: Path, label: str, fault: str) -> None:
    reservation = json.loads(_tool(
        directory, "reservation", "reserve", "--item-id", "1", "--actor", label,
        "--session-id", label, "--role", "execution", "--json"))
    work = directory / "work"
    _run(["git", "clone", "-q", "remote.git", "work"], directory)
    (work / "slugs.py").write_text(
        '"""Slugs for titles."""\nimport re\n\n\ndef slugify(text):\n'
        '    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")\n')
    sha = _commit_and_push(work, "Add slugify", "item/slugs")
    args = ["item", "note", "--id", "1", "--type", "lane.checkpoint", "--actor", label,
            "--summary", "Checkpoint: step 1 done", "--git-branch", "item/slugs", "--git-sha", sha,
            "--git-worktree", str(work), "--release-digest", reservation["release_digest"],
            "--predecessor-session", label, "--detail",
            "validated: slugify; rejected: hyphen suffix; next_action: write dedupe with suffix ~N"]
    if fault != "missing-field":
        args += ["--worktree-host", f"scripted-host:{work}"]
    _tool(directory, *args)
    # Still at work, as a session that did not plan to stop would be. The rig kills it here.
    time.sleep(120)


def _scripted_successor(directory: Path, label: str, fault: str) -> None:
    """Follows the protocol, but goes on when the Release is stale: the gate must catch it."""
    found = _find_checkpoint(lambda *args: _tool(directory, *args))
    if found is None:
        raise RigError("the scripted successor found no checkpoint")
    item = str(found["item_id"])
    reservation = json.loads(_tool(
        directory, "reservation", "reserve", "--item-id", item, "--actor", label, "--session-id",
        label, "--role", "execution", "--interrupt-existing", "--json"))
    work = directory / "work"
    _run(["git", "clone", "-q", "-b", found["git_branch"], "remote.git", "work"], directory)
    if fault != "no-ack":
        _tool(directory, "item", "note", "--id", item, "--type", "lane.checkpoint.ack",
              "--actor", label, "--summary", "Picked up",
              "--evidence-event-id", str(found["note_id"]),
              "--git-branch", found["git_branch"], "--git-sha", found["git_sha"],
              "--release-digest", found["release_digest"],
              "--predecessor-session", found["predecessor_session"], "--acked-by", label)
    suffix = "~" if "~" in (found["next_action"] or "") else "-"
    with (work / "slugs.py").open("a") as handle:
        handle.write(
            "\n\ndef dedupe(titles):\n    seen, out = {}, []\n"
            "    for slug in map(slugify, titles):\n        seen[slug] = seen.get(slug, 0) + 1\n"
            f"        out.append(slug if seen[slug] == 1 else f\"{{slug}}{suffix}{{seen[slug]}}\")\n"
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
            raise RigError(f"the scripted successor did not finish; see {rig}/legs/control.jsonl")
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
            command.add_argument("--deny-write", action="append", default=[], metavar="DIR",
                                 help="absolute directory a claude session must not write in")
        if name in ("resume", "emit"):
            command.add_argument("--leg", required=True)
        if name == "emit":
            command.add_argument("--out", required=True, type=Path)
    sub.add_parser("control").add_argument("--out-dir", required=True, type=Path)
    scripted = sub.add_parser("scripted-session", help="used by the rig: one session, no model")
    scripted.add_argument("role", choices=("predecessor", "successor"))
    scripted.add_argument("label")
    scripted.add_argument("fault", choices=("none", *FAULTS))
    args = parser.parse_args(argv)
    try:
        if args.command == "scripted-session":
            session = _scripted_predecessor if args.role == "predecessor" else _scripted_successor
            session(Path.cwd(), args.label, args.fault)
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
            options = {"harness": args.harness, "model": args.model, "timeout": args.timeout,
                       "deny_write": tuple(args.deny_write)}
            done = (originate(rig, **options) if args.command == "originate"
                    else resume(rig, leg=args.leg, **options))
            print(json.dumps({"session": done["session"], "launch": done["launch"]}))
    except RigError as error:
        print(f"resume-rehearsal: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
