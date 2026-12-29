#!/usr/bin/env python3
"""Wait for CI runs, then wake the agent session that is waiting on them: `agentops ci-wake`.

A long CI run, or one queued behind other jobs on the shared Forgejo runner, used to
end an agent's turn with "CI is queued" and nothing to bring the session back: the
operator had to ping it. This waits for the runs instead and hands the result to the
session that started it:

* In a Codex session (``$CODEX_THREAD_ID`` is set) it detaches into a transient
  ``systemd --user`` unit and returns at once, so the agent can end its turn. When
  the runs finish it queues a message into that thread with ``codex queue --resume``,
  which starts the next turn by itself.
* Anywhere else it waits in the foreground and prints the result. Run it as a
  background command (Claude Code: ``run_in_background``); its exit wakes the session.

Runs are chosen by commit (``--sha``, default: ``HEAD``), by pull request head
(``--pr``) or by id (``--run``). For a commit, the newest run of each workflow counts,
and runs that start later (a publish after CI) are waited for too. A run still
queued after ``--queue-alert`` minutes produces one interim message, because a queue
that long usually means another job holds the runner; the waiter keeps going.
``--timeout`` bounds the whole wait. ``--list`` shows the waiters of this login.

Messages carry only run ids, workflow file names, states, durations and URLs, never
titles or logs, so nothing a third party wrote reaches the agent as an instruction.
Forgejo is read through ``credctl exec repo.read`` (or ``$FORGEJO_TOKEN``), GitHub
through ``gh api``.

Exit status in the foreground: 0 every run succeeded or was skipped, 1 a run failed
or was cancelled, 2 timed out or no run appeared, 3 CI status could not be read.

``agentops ci-wake guard`` is a Stop hook for Codex and Claude Code. A written rule
does not reach a long-lived thread that read its instructions before the rule
existed, so the guard checks each turn's end instead, from facts: it reads the
session transcript for the pull requests this session opened or merged and the
commits it pushed in the last six hours, unless something will bring the session
back anyway (a waiter, a running subagent, a background command that polls CI), asks the forge whether a run of theirs is
queued or running, and if one is and no live waiter wakes this thread, blocks the
stop once with the command to paste; it does not name the same runs to a session
twice. CI of a merge commit or of main/master usually needs no follow-up, so it
blocks only when the final message also says it is waiting for CI. A subagent's
own pushes are in its own transcript and are not counted. Otherwise the message
matters only when there is nothing to ask about or the forge does not answer in
time: then a statement that names CI itself ("CI is queued", "waiting on CI", not
"#4 is waiting for CI") blocks. The git calls and forge lookups share three
seconds, and after four the guard and everything it started are killed, which lets
the stop through. A running Codex subagent is not detected: Codex lists no
background work in its Stop event. It honours the payload's ``stop_hook_active``, so the next stop goes
through; it is silent otherwise, and any error lets the stop go through.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

FORGEJO_URL = "https://git.apps.kotona.app"
FINAL = {"success", "failure", "cancelled", "skipped"}
BAD = {"failure", "cancelled"}
WAITING = {"queued", "blocked"}
TAG = "[agentops ci-wake]"
READ_ATTEMPTS = 10  # consecutive failed reads before giving up
STATE_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/agentops-{os.getuid()}") / "agentops-ci-wake"
# Passed into the detached unit. Tokens are not: they would show in the unit's
# properties, and credctl and gh find their own credentials.
PASS_ENV = ("PATH", "HOME", "USER", "LANG", "XDG_RUNTIME_DIR", "CODEX_HOME",
            "SSL_CERT_FILE", "NIX_SSL_CERT_FILE", "AGENTOPS_FORGEJO_URL")


class ReadError(Exception):
    """CI status could not be read this time."""


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Run:
    id: str
    workflow: str
    state: str  # queued, blocked, running, success, failure, cancelled, skipped, unknown
    url: str
    created: float | None = None
    started: float | None = None
    stopped: float | None = None


def stamp(value) -> float | None:
    """Epoch seconds from an API timestamp; Forgejo's zero time is no time."""
    if not value or str(value).startswith("0001-"):
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


FORGEJO_STATE = {"waiting": "queued", "blocked": "blocked", "running": "running",
                 "success": "success", "failure": "failure", "cancelled": "cancelled",
                 "skipped": "skipped"}
GITHUB_CONCLUSION = {"success": "success", "neutral": "success", "skipped": "skipped",
                     "cancelled": "cancelled", "stale": "cancelled", "failure": "failure",
                     "timed_out": "failure", "startup_failure": "failure",
                     "action_required": "blocked"}


def forgejo_run(raw: dict) -> Run:
    return Run(id=str(raw.get("id")), workflow=str(raw.get("workflow_id") or "?"),
               state=FORGEJO_STATE.get(str(raw.get("status")), "unknown"),
               url=str(raw.get("html_url") or ""), created=stamp(raw.get("created")),
               started=stamp(raw.get("started")), stopped=stamp(raw.get("stopped")))


def github_run(raw: dict) -> Run:
    status = str(raw.get("status"))
    if status == "completed":
        state = GITHUB_CONCLUSION.get(str(raw.get("conclusion")), "unknown")
    elif status == "in_progress":
        state = "running"
    elif status in {"queued", "waiting", "pending", "requested"}:
        state = "queued"
    else:
        state = "unknown"
    workflow = Path(str(raw.get("path") or raw.get("name") or "?")).name
    return Run(id=str(raw.get("id")), workflow=workflow, state=state,
               url=str(raw.get("html_url") or ""), created=stamp(raw.get("created_at")),
               started=stamp(raw.get("run_started_at")),
               stopped=stamp(raw.get("updated_at")) if state in FINAL else None)


def newest_per_workflow(runs: Iterable[Run]) -> list[Run]:
    """A commit's current CI: reruns and older pull-request runs are superseded."""
    best: dict[str, Run] = {}
    for run in runs:
        held = best.get(run.workflow)
        if held is None or _order(run) > _order(held):
            best[run.workflow] = run
    return sorted(best.values(), key=_order)


def _order(run: Run) -> tuple[int, str]:
    return (int(run.id), run.id) if run.id.isdigit() else (0, run.id)


# ---------------------------------------------------------------------------
# Forges
# ---------------------------------------------------------------------------

def parse_repo(spec: str) -> tuple[str, str]:
    """``forgejo:OWNER/NAME``, ``github:OWNER/NAME`` or a Git remote URL."""
    kind, _, slug = spec.partition(":")
    if kind in {"forgejo", "github"} and re.fullmatch(r"[\w.-]+/[\w.-]+", slug):
        return kind, slug
    m = re.match(r"^(?:https?|ssh|git)://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+?)(?:\.git)?/?$", spec) \
        or re.match(r"^(?:[^@/]+@)?([^/:]+):(?!\d+/)(.+?)(?:\.git)?/?$", spec)
    if not m or m.group(2).count("/") != 1:
        raise SystemExit(f"ci-wake: cannot tell the forge and repository from {spec!r}; "
                         "pass --repo forgejo:OWNER/NAME or github:OWNER/NAME")
    return ("github" if m.group(1).lower() == "github.com" else "forgejo"), m.group(2)


def origin_repo() -> str:
    proc = subprocess.run(["git", "remote", "get-url", "origin"], text=True, capture_output=True)
    if proc.returncode != 0:
        raise SystemExit("ci-wake: no --repo given and no origin remote here")
    return proc.stdout.strip()


# False inside the guard: its children stay in its process group, which is killed
# as a whole when the guard is done or out of time.
_OWN_GROUP = True


def _run_tool(argv: list[str], timeout: float = 90) -> str:
    try:
        # Its own process group: credctl runs curl as a grandchild, which would hold
        # the pipes open past a timeout if only the child were killed.
        with subprocess.Popen(argv, text=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=_OWN_GROUP) as proc:
            try:
                out, err = proc.communicate(timeout=timeout)
            except BaseException:
                if _OWN_GROUP:
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
                raise
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReadError(f"{argv[0]}: {exc}") from None
    if proc.returncode != 0:
        detail = (err or out).strip().splitlines()
        raise ReadError(f"{argv[0]} exited {proc.returncode}: {detail[-1][:200] if detail else ''}")
    return out


def forgejo_reader(web: str, slug: str,
                   timeout: Callable[[], float] = lambda: 90) -> Callable[[str], dict]:
    def read(path: str) -> dict:
        url = f"{web}/api/v1/repos/{slug}/{path}"
        token = os.environ.get("FORGEJO_TOKEN")
        if token:
            req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       "Authorization": f"token {token}"})
            try:
                with urllib.request.urlopen(req, timeout=timeout()) as resp:
                    return json.load(resp)
            except (urllib.error.URLError, OSError, ValueError) as exc:
                raise ReadError(f"{url}: {exc}") from None
        out = _run_tool(["credctl", "exec", "repo.read", "--repository", f"forgejo:{slug}", "--",
                         "bash", "-c",
                         'curl -fsS --max-time 60 -H "Authorization: token $FJ_TOKEN" "$1"',
                         "_", url], timeout())
        try:
            return json.loads(out)
        except ValueError as exc:
            raise ReadError(f"{url}: not JSON ({exc})") from None
    return read


def github_reader(slug: str,
                  timeout: Callable[[], float] = lambda: 90) -> Callable[[str], dict]:
    def read(path: str) -> dict:
        out = _run_tool(["gh", "api", f"repos/{slug}/{path}"], timeout())
        try:
            return json.loads(out)
        except ValueError as exc:
            raise ReadError(f"gh api {path}: not JSON ({exc})") from None
    return read


class Forge:
    def __init__(self, kind: str, slug: str, read: Callable[[str], dict]) -> None:
        self.kind, self.slug, self.read = kind, slug, read
        self.to_run = forgejo_run if kind == "forgejo" else github_run

    def run(self, run_id: str) -> Run:
        return self.to_run(self.read(f"actions/runs/{run_id}"))

    def runs_for_sha(self, sha: str) -> list[Run]:
        if self.kind == "forgejo":
            raw = self.read(f"actions/runs?head_sha={urllib.parse.quote(sha)}&limit=50")
        else:
            raw = self.read(f"actions/runs?head_sha={urllib.parse.quote(sha)}&per_page=50")
        runs = [self.to_run(r) for r in raw.get("workflow_runs") or []]
        # Forgejo matches the full hash only; keep the filter for both.
        return newest_per_workflow(runs)

    def pr_head(self, number: int) -> str:
        head = (self.read(f"pulls/{number}").get("head") or {}).get("sha")
        if not head:
            raise ReadError(f"pull request {number} has no head commit")
        return str(head)


# ---------------------------------------------------------------------------
# Waiting
# ---------------------------------------------------------------------------

@dataclass
class Settings:
    timeout: float = 6 * 3600
    queue_alert: float = 30 * 60  # 0: never
    interval: float = 30
    max_interval: float = 120
    appear_grace: float = 15 * 60  # how long a commit may have no runs
    settle: float = 0  # how long a finished commit must stay finished


@dataclass
class Outcome:
    kind: str  # done, timeout, none, error
    code: int
    message: str
    runs: list[Run]


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    if hours:
        return f"{hours}h{rest // 60:02d}m"
    if rest >= 60:
        return f"{rest // 60}m"
    return f"{rest}s"


def run_line(run: Run, now: float) -> str:
    if run.state in FINAL:
        queued = duration(run.started - run.created) if run.started and run.created else None
        ran = duration(run.stopped - run.started) if run.stopped and run.started else None
        timing = ", ".join(x for x in (f"ran {ran}" if ran else "",
                                       f"queued {queued}" if queued else "") if x)
    elif run.state == "running":
        timing = f"running for {duration(now - run.started)}" if run.started else "running"
    elif run.state in WAITING:
        when = datetime.fromtimestamp(run.created).strftime("%H:%M") if run.created else "?"
        timing = f"{run.state} since {when} ({duration(now - run.created) if run.created else '?'})"
    else:
        timing = run.state
    state = run.state if run.state in FINAL else ""
    head = f"- run {run.id} {run.workflow}"
    body = ": ".join(x for x in (state, timing) if x)
    return f"{head}: {body} {run.url}".rstrip() if body else f"{head} {run.url}".rstrip()


def wait(fetch: Callable[[], list[Run]], say: Callable[[str], None], target: str,
         settings: Settings, clock: Callable[[], float] = time.time,
         sleep: Callable[[float], None] = time.sleep, stop_hint: str = "",
         observe: Callable[[list[Run]], None] = lambda runs: None) -> Outcome:
    start = clock()
    delay = settings.interval
    errors, last_error = 0, ""
    alerted = False
    runs: list[Run] = []
    settled: tuple[frozenset, float] | None = None
    while True:
        now = clock()
        try:
            runs = fetch()
            errors = 0
            observe(runs)
        except ReadError as exc:
            errors, last_error = errors + 1, str(exc)
            if errors >= READ_ATTEMPTS:
                return Outcome("error", 3, (
                    f"{TAG} Could not read CI status for {target} after {errors} attempts: "
                    f"{last_error}. The runs may still be going; check them yourself."), runs)
        else:
            if not runs:
                if now - start >= settings.appear_grace:
                    return Outcome("none", 2, (
                        f"{TAG} No CI run appeared for {target} within "
                        f"{duration(settings.appear_grace)}. Check that the push or pull "
                        "request triggered CI."), runs)
            elif all(r.state in FINAL for r in runs):
                ids = frozenset(r.id for r in runs)
                if settled is None or settled[0] != ids:
                    settled = (ids, now)
                if now - settled[1] >= settings.settle:
                    return finished(runs, target, now - start, now)
            else:
                settled = None
                if settings.queue_alert and not alerted:
                    stuck = [r for r in runs if r.state in WAITING
                             and now - (r.created or start) >= settings.queue_alert]
                    if stuck:
                        alerted = True
                        say("\n".join([
                            f"{TAG} CI for {target} is still queued after "
                            f"{duration(max(now - (r.created or start) for r in stuck))}:",
                            *(run_line(r, now) for r in runs),
                            "Another job is probably holding the runner. This waiter keeps "
                            "watching and sends another message when the runs finish."
                            + (f" {stop_hint}" if stop_hint else "")]))
        if now - start >= settings.timeout:
            return Outcome("timeout", 2, "\n".join([
                f"{TAG} Stopped waiting for CI on {target} after {duration(now - start)}; "
                "not finished yet:",
                *(run_line(r, now) for r in runs),
                "Decide whether to wait longer (start agentops ci-wake again) or find out "
                "what holds the runner."]), runs)
        # After the runs finish, check again soon so a settle period is short.
        pause = min(delay, settings.settle) if settled and settings.settle else delay
        sleep(max(1.0, pause))
        delay = min(delay * 1.5, settings.max_interval)


def finished(runs: list[Run], target: str, waited: float, now: float) -> Outcome:
    bad = [r for r in runs if r.state in BAD]
    verdict = "all passed" if not bad else f"{len(bad)} of {len(runs)} did not pass"
    return Outcome("done", 1 if bad else 0, "\n".join([
        f"{TAG} CI for {target} finished after {duration(waited)}: {verdict}.",
        *(run_line(r, now) for r in runs),
        "Continue the work that was waiting on this CI."]), runs)


# ---------------------------------------------------------------------------
# Telling the session
# ---------------------------------------------------------------------------

def codex_notifier(thread: str) -> Callable[[str], None]:
    def say(text: str) -> None:
        for attempt in range(3):
            proc = subprocess.run(["codex", "queue", "--thread", thread, "--message", text,
                                   "--resume"], text=True, capture_output=True)
            if proc.returncode == 0:
                print(f"queued for thread {thread}: {text.splitlines()[0]}", flush=True)
                return
            print(f"codex queue failed ({proc.returncode}): {proc.stderr.strip()[:300]}",
                  file=sys.stderr, flush=True)
            time.sleep(10 * (attempt + 1))
        print(f"could not reach thread {thread}; message was:\n{text}", file=sys.stderr, flush=True)
    return say


def print_notifier(text: str) -> None:
    print(text, flush=True)


# ---------------------------------------------------------------------------
# Detaching and bookkeeping
# ---------------------------------------------------------------------------

def unit_name(slug: str, now: float) -> str:
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", slug.split("/")[-1])[:40]
    return f"agentops-ci-wake-{name}-{int(now)}"


def child_args(waiter: list[str], thread: str, unit: str) -> list[str]:
    """The detached waiter's command. `waiter` names repository and runs explicitly:
    a user unit starts in the home directory, where HEAD and origin mean nothing."""
    return [sys.executable, str(Path(__file__).resolve()), *waiter, "--foreground",
            "--wake-codex", thread, "--unit-name", unit]


def detach_command(waiter: list[str], thread: str, unit: str, target: str,
                   env: dict[str, str]) -> list[str]:
    setenv = [f"--setenv={k}={env[k]}" for k in PASS_ENV if env.get(k)]
    return ["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}",
            f"--description=agentops ci-wake: {target}", *setenv,
            *child_args(waiter, thread, unit)]


def detach(waiter: list[str], thread: str, slug: str, target: str) -> int:
    unit = unit_name(slug, time.time())
    if shutil.which("systemd-run"):
        cmd = detach_command(waiter, thread, unit, target, dict(os.environ))
        proc = subprocess.run(cmd, text=True, capture_output=True)
        if proc.returncode == 0:
            print(f"Waiting for CI on {target} in the background (unit {unit}).\n"
                  f"This thread gets a message when the runs finish, and one interim message "
                  f"if they sit queued. End your turn now.\n"
                  f"Follow it: journalctl --user -u {unit} -f   Stop it: systemctl --user stop {unit}")
            return 0
        print(f"systemd-run failed ({proc.stderr.strip()[:300]}); falling back to a "
              "detached process", file=sys.stderr)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log = STATE_DIR / f"{unit}.log"
    child = child_args(waiter, thread, unit)
    with open(log, "ab") as out:
        # Match the user unit's working directory. The caller's worktree can be
        # removed before the waiter invokes codex queue.
        proc = subprocess.Popen(child, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                cwd=Path.home(), start_new_session=True)
    print(f"Waiting for CI on {target} in the background (pid {proc.pid}, log {log}).\n"
          "This thread gets a message when the runs finish. End your turn now.")
    return 0


def record(key: str, data: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_DIR / f".{key}.tmp"
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(STATE_DIR / f"{key}.json")
    except OSError:
        pass  # bookkeeping only


def list_waiters() -> int:
    now = time.time()
    rows = []
    for path in sorted(STATE_DIR.glob("*.json")) if STATE_DIR.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("outcome") and now - data.get("updated", now) > 2 * 86400:
            path.unlink(missing_ok=True)
            continue
        runs = ", ".join(f"{r['id']} {r['workflow']} {r['state']}" for r in data.get("runs", []))
        status = data.get("outcome") or "waiting"
        rows.append(f"{data.get('key')}  {status:8}  {data.get('target')}  "
                    f"since {datetime.fromtimestamp(data.get('started', now)):%m-%d %H:%M}"
                    f"  wakes {data.get('wakes') or 'stdout'}\n    {runs or 'no runs seen yet'}")
    print("\n".join(rows) if rows else "No ci-wake waiters.")
    return 0


def wakes(thread: str | None, env: dict[str, str]) -> str | None:
    """The thread a waiter wakes, keyed as the workbench keys threads. A foreground
    waiter in a Claude Code session wakes it by exiting, so it names that session."""
    if thread:
        return f"codex:{thread}"
    if env.get("CLAUDE_CODE_SESSION_ID"):
        return f"claude:{env['CLAUDE_CODE_SESSION_ID']}"
    return None


def live_waiter(thread: str, now: float, state_dir: Path | None = None) -> bool:
    """Whether a ci-wake waiter that has not finished wakes `thread` ("codex:ID")."""
    state_dir = state_dir or STATE_DIR
    for path in state_dir.glob("*.json") if state_dir.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("wakes") != thread or data.get("outcome"):
                continue
            if now - float(data.get("updated") or data.get("started") or 0) > 3600:
                continue  # stopped recording: killed, or the machine slept through it
            pid = data.get("pid")
            if pid is not None and not _alive(int(pid)):
                continue
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        return True
    return False


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return pid > 0


# ---------------------------------------------------------------------------
# Stop-hook guard: what this session touched (from its transcript)
# ---------------------------------------------------------------------------

BUDGET = 3.0  # seconds shared by the git calls and forge lookups
HARD_STOP = 4.0  # seconds after which the guard is killed, whatever it is doing
RECENT = 6 * 3600  # older actions are left alone; a waiter's default timeout
TAIL = 16 << 20  # bytes of transcript read, from its end
MAX_TARGETS = 4
NEW_PUSH = 120  # a commit this fresh with no run yet is not known to have none
PENDING = {"queued", "blocked", "running"}
DEFAULT_BRANCHES = {"main", "master"}
SEEN_KEPT = 3 * 86400  # seconds a session's record of named runs is kept
# A background command that will end, and wake the session, when CI does.
POLLS_CI = re.compile(r"ci-wake(?!.* guard)|\bgh\s+(?:pr\s+(?:checks|view)|run)\b"
                      r"|\bfj\s[^;&|\n]*\bpr\s+status\b"
                      r"|\bcredctl\s+forge\s+(?:pr\.show|actions\.(?:runs|jobs|tasks))\b"
                      r"|actions/(?:runs|tasks)|commits/[^/\s]+/status")

# A command that writes to a forge. Matched at a command position, also inside
# `bash -c '...'`; a wrong match only costs a lookup.
# The alternatives of a repeated group never match the same text in two ways,
# and the repeats are bounded: both decide how long a failed match takes.
_VALUE = r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s\"'])"  # one quoted part or character
_AT = r"(?:^|[;&|('\"\n]|\$\()[ \t]*(?:\w+=" + _VALUE + r"*[ \t]+){0,8}"
_REST = r"(?P<args>[^;&|\n'\")]*)"
GIT_PUSH = re.compile(_AT + r"git(?P<opts>(?:[ \t]+-[Cc][ \t]+" + _VALUE + r"+"
                      r"|[ \t]+(?!-[Cc](?![\w-]))-[\w-]+(?:=\S+)?){0,12})[ \t]+push\b" + _REST)
PR_CREATE = re.compile(_AT + r"(?:(?:gh|fj)[ \t]+pr[ \t]+create|credctl[ \t]+forge[ \t]+pr\.create)\b")
PR_CHANGE = re.compile(_AT + r"(?:(?:gh|fj)[ \t]+pr[ \t]+(?:merge|ready)|credctl[ \t]+merge)\b"
                       r"(?P<args>(?:\"[^\"\n]*\"|'[^'\n]*'|[^;&|\n'\")])*)")
REPO_FLAG = re.compile(r"(?:^|\s)(?:--repo(?:sitory)?|-R)(?:[ \t]+|=)[\"']?"
                       r"(?:(forgejo|github):)?([\w.-]+/[\w.-]+)?")
# `R=owner/name` and the like, so `-R $R` is read as what it says.
ASSIGNED = re.compile(r"(?:^|[;\n]|&&)[ \t]*(\w+)=([\"']?)([\w./:-]+)\2(?=[ \t]*(?:[;\n]|&&|$))")
API_MERGE = re.compile(r"/pulls/(\d+)/merge\b")
PR_URL = re.compile(r"https://([\w.-]+)/([\w.-]+/[\w.-]+)/pulls?/(\d+)")
HINT = re.compile(r"push|\bpr\b|/pulls")
HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n.*?^[ \t]*\2[ \t]*$", re.S | re.M)
# A ref line of `git push`: "abc..def main -> main", "* [new branch] x -> x".
REF_LINE = re.compile(r"^(?:To (?P<to>\S+)|[ \t]*(?:[+*][ \t]*)?(?:\[new (?:branch|tag)\]|"
                      r"[0-9a-f]{7,40}\.\.\.?(?P<sha>[0-9a-f]{7,40}))[ \t]+\S+ -> (?P<dst>[^\s\"'}]+))",
                      re.M)


@dataclass(frozen=True)
class Target:
    kind: str
    slug: str
    pr: int | None = None
    ref: str = ""  # commit hash (maybe short) or branch name
    when: float = 0
    main: bool = False  # pushed to main or master


def forge_of(url: str) -> tuple[str, str] | None:
    """(kind, OWNER/NAME) of a remote or web URL on GitHub or our Forgejo, else None."""
    m = re.match(r"^(?:(?:https?|ssh|git)://)?(?:[^@/\s]+@)?([\w.-]+)(?::\d+)?[:/]+"
                 r"([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url)
    if not m:
        return None
    host, slug = m.group(1).lower(), m.group(2)
    home = urllib.parse.urlsplit(os.environ.get("AGENTOPS_FORGEJO_URL", FORGEJO_URL)).hostname or ""
    if host == "github.com" or host.startswith("github-"):  # an ssh alias
        return "github", slug
    domain = home.split(".", 1)[-1]
    if host == home or (host.startswith("forgejo") and host.split(".", 1)[-1] == domain):
        return "forgejo", slug
    return None


_deadline = float("inf")  # the guard's, in time.monotonic()


def _git(cwd: str, *args: str) -> str:
    left = min(0.5, _deadline - time.monotonic())
    if left <= 0:
        return ""
    try:
        proc = subprocess.run(["git", "-C", cwd, *args], text=True, capture_output=True,
                              timeout=left, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _directory(command: str, upto: int, opts: str, cwd: str) -> str:
    """Where a command ran: its last `cd` before the match, then any `git -C`."""
    moves = re.findall(r"(?:^|[;&|(\n'\"])[ \t]*cd[ \t]+(\"[^\"]*\"|'[^']*'|[^\s;&|)'\"]+)",
                       command[:upto])[-1:]
    moves += re.findall(r"-C[ \t]+(\"[^\"]*\"|'[^']*'|\S+)", opts)
    for move in moves:
        cwd = os.path.join(cwd, os.path.expanduser(move.strip("\"'")))
    return cwd


def _pushed(command: str, m: re.Match, cwd: str, output: str, failed: bool,
            when: float) -> list[Target]:
    args = m.group("args").split()
    if {"--dry-run", "-n", "--delete", "-d"} & set(args):
        return []
    here = _directory(command, m.start("opts"), m.group("opts"), cwd)
    words = [a for a in args if not a.startswith("-") and ">" not in a]
    remote = words[0] if words else "origin"
    direct = remote if forge_of(remote) else None  # pushed to a URL, not a remote name
    found, url, lines = [], None, 0
    for line in REF_LINE.finditer(output):
        if line.group("to"):
            url = line.group("to")
            continue
        dst = line.group("dst")
        # Without a "To" line (output cut by `tail`), leave fetch output alone.
        if url is None and (dst.startswith(remote + "/") or re.search(r"\b(fetch|pull)\b", command)):
            continue
        lines += 1
        where = forge_of(url or _git(here, "remote", "get-url", "--push", remote))
        if where:
            found.append(Target(*where, ref=line.group("sha") or dst, when=when,
                                main=dst in DEFAULT_BRANCHES))
    if lines or failed or "failed to push" in output or "fatal: " in output:
        return found
    # A quiet push, or output not yet in: ask the checkout what was pushed.
    where = forge_of(url or direct or _git(here, "remote", "get-url", "--push", remote))
    spec = words[1] if len(words) > 1 else "HEAD"
    dst = spec.split(":")[-1].removeprefix("refs/heads/")
    rev = "@{push}" if dst == "HEAD" else f"refs/remotes/{remote}/{dst}"
    if direct:  # no remote-tracking ref: what was sent
        rev = spec.split(":")[0].lstrip("+") or "HEAD"
    sha = _git(here, "rev-parse", "--verify", rev) if where else ""
    if dst == "HEAD":
        dst = _git(here, "rev-parse", "--abbrev-ref", "@{push}").split("/", 1)[-1]
    return [Target(*where, ref=sha, when=when, main=dst in DEFAULT_BRANCHES)] if sha else []


def targets_of(command: str, cwd: str, output: str, failed: bool, when: float) -> list[Target]:
    """The pull requests and pushed commits one shell command touched."""
    command = HEREDOC.sub(r"\3", command.replace("\\\n", " "))
    for name, _, value in ASSIGNED.findall(command):
        command = re.sub(rf"\$(?:{name}\b|\{{{name}\}})", lambda _: value, command)
    found: list[Target] = []
    for m in GIT_PUSH.finditer(command):
        found += _pushed(command, m, cwd, output, failed, when)

    def urls(text: str) -> None:
        for host, slug, number in PR_URL.findall(text):
            where = forge_of(f"https://{host}/{slug}")
            if where:
                found.append(Target(*where, pr=int(number), when=when))

    posted = re.search(r"/pulls(?![\w/])", command) and re.search(r"-X ?POST|--data|\s-d\s", command)
    if PR_CREATE.search(command) or posted:
        # credctl also repeats the description, which may name other pull requests
        urls("\n".join(re.findall(r'"html_url": "([^"]+)"', output)) or output)
    for m in PR_CHANGE.finditer(command):
        args = m.group("args")
        number = re.search(r"(?:^|[ \t])#?(\d+)(?=[ \t]|$)", args)
        if not number:
            urls(args)
            continue
        flag = REPO_FLAG.search(args)
        if flag:  # named, but perhaps by something unreadable: do not guess
            where = (flag.group(1) or "github", flag.group(2)) if flag.group(2) else None
        else:
            where = forge_of(_git(_directory(command, m.start("args"), "", cwd),
                                  "remote", "get-url", "origin"))
        if where:
            found.append(Target(*where, pr=int(number.group(1)), when=when))
    api = API_MERGE.search(command)
    if api and "POST" in command:
        path = re.search(r"/repos/([\w.-]+/[\w.-]+)/pulls/", command)
        flag = REPO_FLAG.search(command)
        slug = path.group(1) if path else flag.group(2) if flag else None
        if slug:
            kind = "github" if "api.github.com" in command else "forgejo"
            found.append(Target(kind, slug, pr=int(api.group(1)), when=when))
    return found


def _text(content) -> str:
    """The text of a tool result, in either tool's shape."""
    if isinstance(content, list):
        content = "\n".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
    return content if isinstance(content, str) else ""


def _codex_commands(item: dict) -> list[tuple[str, str]]:
    """(command, workdir) pairs of a Codex tool call."""
    if item.get("type") == "function_call":
        try:
            args = json.loads(item.get("arguments") or "{}")
            command = args.get("cmd") or args.get("command") or ""
        except (ValueError, AttributeError):
            return []
        if isinstance(command, list):
            shell = command[1:2] in (["-c"], ["-lc"])
            command = command[-1] if shell else " ".join(map(str, command))
        return [(str(command), str(args.get("workdir") or ""))] if command else []
    # custom_tool_call "exec": JavaScript calling tools.exec_command({cmd: ..., workdir: ...})
    source = str(item.get("input") or "")
    found = []
    for m in re.finditer(r"\bcmd[\"']?\s*:\s*(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'"
                         r"|`(?:[^`\\]|\\.)*`)", source):
        literal = m.group(1)
        try:
            command = json.loads(literal) if literal[0] == '"' else \
                literal[1:-1].replace("\\n", "\n").replace("\\'", "'")
        except ValueError:
            continue
        workdir = re.search(r"\bworkdir[\"']?\s*:\s*[\"']([^\"']+)", source)
        found.append((command, workdir.group(1) if workdir else ""))
    return found


def shell_calls(lines: Iterable[bytes], cwd: str):
    """(command, cwd, output, failed, when) for the shell calls in Claude Code or
    Codex transcript lines. Subagent (sidechain) entries are not this session's."""
    calls: dict[str, tuple[list[tuple[str, str]], float]] = {}
    for raw in lines:
        is_call = (b'"tool_use"' in raw or b'_call"' in raw) and \
            (b"push" in raw or b"pr " in raw or b"pr.create" in raw or b"/pulls" in raw)
        is_result = bool(calls) and (b'"tool_result"' in raw or b'_call_output"' in raw)
        if not (is_call or is_result):
            continue
        try:
            entry = json.loads(raw)
            if entry.get("isSidechain"):
                continue
            item = entry.get("payload")
            if isinstance(item, dict):  # Codex rollout
                blocks = [item]
            else:
                content = entry["message"]["content"]
                blocks = content if isinstance(content, list) else []
            when = stamp(entry.get("timestamp"))
            for block in blocks:
                kind = block.get("type")
                if kind in ("tool_use", "function_call", "custom_tool_call") and when:
                    if kind == "tool_use":
                        command = (block.get("input") or {}).get("command")
                        found = [(command, "")] if isinstance(command, str) else []
                    else:
                        found = _codex_commands(block)
                    found = [(c, os.path.join(str(entry.get("cwd") or cwd), w))
                             for c, w in found if HINT.search(c)]
                    if found:
                        key = block.get("id") if kind == "tool_use" else block.get("call_id")
                        calls[str(key)] = (found, when)
                elif kind in ("tool_result", "function_call_output", "custom_tool_call_output"):
                    key = str(block.get("tool_use_id") or block.get("call_id"))
                    if key not in calls:
                        continue
                    found, started = calls.pop(key)
                    output = _text(block.get("content", block.get("output")))
                    if kind != "tool_result":  # Codex nests the streams in JSON
                        output = re.sub(r'"(?:output|stdout)":\s*"', "\n",
                                        output.replace("\\n", "\n"))
                    for command, where in found:
                        yield command, where, output, bool(block.get("is_error")), started
        except (ValueError, KeyError, TypeError, AttributeError):
            continue


def transcript_of(payload: dict, tool: str) -> Path | None:
    path = payload.get("transcript_path")
    if isinstance(path, str) and path:
        return Path(path)
    session = payload["session_id"]
    if tool != "codex" or not re.fullmatch(r"[0-9a-f-]{36}", session):
        return None
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return next(home.glob(f"sessions/*/*/*/rollout-*-{session}.jsonl"), None)


def recent_targets(path: Path | None, cwd: str, now: float) -> list[Target]:
    """What the session touched lately, newest first, at most MAX_TARGETS."""
    if path is None or not path.is_file():
        return []
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - TAIL))
        lines = handle.read(TAIL).split(b"\n")
    found: dict[tuple, Target] = {}
    for command, where, output, failed, when in shell_calls(lines[size > TAIL:], cwd):
        if now - when > RECENT:
            continue
        for t in targets_of(command, where, output, failed, when):
            key = (t.kind, t.slug, t.pr, t.ref)
            found.pop(key, None)  # keep the order of the latest touch
            found[key] = t
    return list(found.values())[::-1][:MAX_TARGETS]


# ---------------------------------------------------------------------------
# Stop-hook guard: what the forge says about it
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Waiting:
    what: str  # "github:o/r pull request 7"
    command: str
    runs: tuple[str, ...]  # the pending run ids
    sha: str
    quiet: bool  # merge commit or default branch: only if the message says so


def guard_forge(kind: str, slug: str, deadline: float) -> Forge:
    def left() -> float:
        return max(0.05, deadline - time.monotonic())
    web = os.environ.get("AGENTOPS_FORGEJO_URL", FORGEJO_URL).rstrip("/")
    read = forgejo_reader(web, slug, left) if kind == "forgejo" else github_reader(slug, left)
    return Forge(kind, slug, read)


def look_up(target: Target, forge: Forge, now: float) -> Waiting | None:
    """The pending CI of one target, None if it has none. ReadError: cannot tell."""
    name = f"{target.kind}:{target.slug}"
    quiet = target.main
    if target.pr is not None:
        data = forge.read(f"pulls/{target.pr}")
        merged = quiet = bool(data.get("merged"))
        if data.get("state") == "closed" and not merged:
            return None
        sha = data.get("merge_commit_sha") if merged else (data.get("head") or {}).get("sha")
        what = f"{name} pull request {target.pr}"
        select = f"--sha {sha}" if merged else f"--pr {target.pr}"
        if merged:
            what += f" (merge commit {str(sha)[:8]})"
    else:
        sha = target.ref
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            if ".." in sha or not re.fullmatch(r"[\w./-]+", sha):
                return None
            if target.kind == "github":
                sha = forge.read(f"commits/{sha}").get("sha")
            elif re.fullmatch(r"[0-9a-f]{7,39}", sha):
                sha = forge.read(f"git/commits/{sha}").get("sha")
            else:
                branch = forge.read(f"branches/{urllib.parse.quote(sha)}")
                sha = (branch.get("commit") or {}).get("id")
        what, select = f"{name} commit {str(sha)[:8]}", f"--sha {sha}"
    if not re.fullmatch(r"[0-9a-f]{40}", str(sha)):
        raise ReadError(f"no commit for {name}")
    runs = forge.runs_for_sha(sha)
    if not runs and now - target.when < NEW_PUSH:
        raise ReadError(f"no run yet for {name}")
    pending = tuple(f"{name}/{r.id}" for r in runs if r.state in PENDING)
    command = f"agentops ci-wake --repo {name} {select}"
    return Waiting(what, command, pending, sha, quiet) if pending else None


def look_up_all(targets: list[Target], deadline: float, now: float) -> tuple[list[Waiting], bool]:
    """Ask about all targets in parallel; also say whether any could not be answered."""
    answers: list = [ReadError("timed out")] * len(targets)

    def ask(i: int, t: Target) -> None:
        try:
            answers[i] = look_up(t, guard_forge(t.kind, t.slug, deadline), now)
        except Exception as exc:  # noqa: BLE001 - counted as "cannot tell"
            answers[i] = ReadError(type(exc).__name__)

    threads = [threading.Thread(target=ask, args=(i, t), daemon=True)
               for i, t in enumerate(targets)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()) + 0.2)
    done = list(answers)
    # A merge and a push can name one commit (a fast-forward landing): one of each
    # command, and quiet if any of them is.
    quiet = {a.sha for a in done if isinstance(a, Waiting) and a.quiet}
    waiting = {a.command: replace(a, quiet=a.sha in quiet) for a in done if isinstance(a, Waiting)}
    return list(waiting.values()), any(isinstance(a, ReadError) for a in done)


# ---------------------------------------------------------------------------
# Stop-hook guard: the decision
# ---------------------------------------------------------------------------

# The fallback, for when the forge cannot be asked: only a statement that names CI
# itself. "check", "run" and "workflow" alone mean too many other things.
_STATE = (r"(?:queued|pending|running|in\s+(?:the\s+)?queue|in\s+progress"
          r"|not\s+(?:yet\s+)?(?:started|finished|completed?|done))")
CI_WAITING = re.compile(
    r"\bCI\b(?:\s+(?:run|job|build|check|workflow|pipeline)s?(?:\s+#?\d+)?)?"
    r"(?:\s+(?:on|for|of)\s+(?:PR\s*)?[\w#./-]+)?(?:\s+(?:is|are))?"
    r"(?:\s+(?:still|now|currently|just))?\s*:?\s+" + _STATE + r"\b"
    r"|\bCI\b[^.;]{0,40}?\b[1-9]\d*\s+(?:queued|pending|running)\b"
    r"|\bCI\b[^.;]{0,30}?\b(?:has|have)(?:n't|\s+not)\s+(?:yet\s+)?(?:started|finished|completed)\b"
    r"|(?:^\W{0,20}|[,:(—]\s*|\bI(?:'|’)?m\s+|\bI am\s+|\bwe(?:'re|’re| are)\s+)"
    r"(?:(?:still|now|currently)\s+)?waiting\s+(?:on|for)\s+(?:(?:the|its|their|PR(?:\s*#?\d+)?(?:'s)?)\s+){0,2}CI\b",
    re.I)
# "no CI is pending", "it was queued for an hour", "when CI is queued": not waiting now.
NOT_PENDING = re.compile(
    r"\b(?:no|nothing|none|never|isn't|aren't|wasn't|weren't|was|were|been|no\s+longer)"
    r"\b(?:\W+\w+){0,3}?\W+(?:queued|pending|running|in\s+(?:the\s+)?queue|in\s+progress"
    r"|waiting)\b|\b(?:if|when|whenever|unless)\b[^,]*\bCI\b", re.I)
FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
# Sentences and lines. Not at colons: "CI status: 2 pending" is one statement.
CLAUSE = re.compile(r"(?<=[^\d\s][.!?;])\s+|\n+")


def says_ci_pending(text: str) -> bool:
    return any(CI_WAITING.search(clause) and not NOT_PENDING.search(clause)
               and "ci-wake" not in clause.lower()  # talk about the waiter itself
               # Runs of blanks become one first: the patterns are quadratic in them.
               for clause in CLAUSE.split(re.sub(r"[^\S\n]+", " ", FENCE.sub(" ", text))))


def will_wake(tasks) -> bool:
    """Claude Code lists the session's in-flight background work in its Stop event. A
    subagent (or a workflow of them) wakes the session when it ends, and so does a
    command that polls CI. A dev server or a disk watcher says nothing about CI."""
    return isinstance(tasks, list) and any(
        isinstance(t, dict) and t.get("status") in ("running", "pending")
        and (t.get("type") in ("subagent", "workflow")
             or POLLS_CI.search(str(t.get("command") or "")))
        for t in tasks)


def told_before(session: str, waiting: list[Waiting], state_dir: Path | None) -> bool:
    """Whether every pending run has been named to this session already; remember them.
    A session that ended its turn anyway has decided, so it is not asked again."""
    name = re.sub(r"[^\w-]", "_", session)
    path = (state_dir or STATE_DIR) / f"guard-{name}.seen"
    try:
        seen = set(path.read_text(encoding="utf-8").split())
    except OSError:
        seen = set()
    new = {run for w in waiting for run in w.runs} - seen
    if new:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(sorted(seen | new)), encoding="utf-8")
            for old in path.parent.glob("guard-*.seen"):
                if old.stat().st_mtime < time.time() - SEEN_KEPT:
                    old.unlink(missing_ok=True)
        except OSError:
            pass  # asking twice is the lesser fault
    return not new


def guard_reason(tool: str, session: str, waiting: list[Waiting]) -> str:
    who = "thread" if tool == "codex" else "session"
    suffix = f" --wake-codex {session}" if tool == "codex" else ""
    how = ("with escalation (it needs network and the user systemd manager); it detaches at "
           "once and queues a message into this thread when the runs finish" if tool == "codex"
           else "as a background command (Bash with run_in_background); its exit wakes this "
                "session")
    none = (f"no `agentops ci-wake` waiter is registered for this {who}, "
            "so nothing will bring it back")
    if waiting:
        head = (f"agentops ci-wake guard: CI is queued or running for work this {who} pushed, "
                f"opened or merged, and {none}:\n"
                + "\n".join(f"- {w.what}: {len(w.runs)} run(s) pending" for w in waiting))
        commands = "\n".join(f"  {w.command}{suffix}" for w in waiting)
        tail = ("If this CI needs no follow-up, end the turn; this guard does not ask about these "
                "runs again.")
    else:
        head = f"agentops ci-wake guard: your last message says CI is still pending, and {none}."
        commands = (f"  agentops ci-wake --repo forgejo:OWNER/NAME --pr N{suffix}\n"
                    "Choose the runs with --pr N, --run ID (repeatable) or --sha SHA, and pass "
                    "--repo forgejo:OWNER/NAME or github:OWNER/NAME unless the CI belongs to "
                    "the origin of your working directory.")
        tail = "If no CI is actually pending, end the turn; this guard does not stop it twice."
    return f"{head}\nBefore you end the turn, start a waiter {how}:\n{commands}\n{tail}"


def guard(stdin, stdout, now: float | None = None, state_dir: Path | None = None) -> int:
    """Stop hook: block a turn that ends on pending CI without a waiter, once.
    Always exits 0; blocking is the JSON decision both tools read from stdout."""
    global _deadline
    try:
        deadline = _deadline = time.monotonic() + BUDGET
        now = time.time() if now is None else now
        payload = json.loads(stdin.read(4 << 20) or "null")
        if not isinstance(payload, dict) or payload.get("stop_hook_active"):
            return 0
        message, session = payload.get("last_assistant_message"), payload.get("session_id")
        if not isinstance(session, str) or not session:
            return 0
        tool = "codex" if "turn_id" in payload else "claude"
        if live_waiter(f"{tool}:{session}", now, state_dir) \
                or will_wake(payload.get("background_tasks")):
            return 0
        targets = recent_targets(transcript_of(payload, tool), str(payload.get("cwd") or "/"), now)
        # With nothing to ask about, the forge has no answer either: only the words are left.
        waiting, unknown = look_up_all(targets, deadline, now) if targets else ([], True)
        says = isinstance(message, str) and says_ci_pending(message[-8000:])
        if not says:
            waiting = [w for w in waiting if not w.quiet]
        if waiting:
            if told_before(session, waiting, state_dir):
                return 0
        elif not (unknown and says):
            return 0
        stdout.write(json.dumps({"decision": "block",
                                 "reason": guard_reason(tool, session, waiting)}) + "\n")
        stdout.flush()
    except Exception:  # noqa: BLE001 - a broken guard must never hold a session
        pass
    finally:
        _deadline = float("inf")
    return 0


def supervised(work: Callable[[], object], limit: float = HARD_STOP) -> int:
    """Run `work` in a forked process group of its own, and kill the group when it
    returns or after `limit` seconds, whatever it is doing: a regular expression
    that never ends cannot be interrupted from inside. Always 0: the stop goes through."""
    global _OWN_GROUP
    sys.stdout.flush()
    child = os.fork()
    if child == 0:
        try:
            os.setpgid(0, 0)
            _OWN_GROUP = False
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
            signal.alarm(int(limit) + 1)  # should the parent be killed outright
            work()
            sys.stdout.flush()
        finally:
            os._exit(0)

    def stop(*_args) -> None:
        for kill in (os.killpg, os.kill):  # the child may not have its group yet
            try:
                kill(child, signal.SIGKILL)
            except OSError:
                pass

    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, lambda *_: (stop(), os._exit(0)))
    deadline = time.monotonic() + limit
    while os.waitpid(child, os.WNOHANG) == (0, 0) and time.monotonic() < deadline:
        time.sleep(0.01)
    stop()  # the child if it is still there, and anything it left behind
    return 0


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def minutes(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of minutes: {value!r}") from None
    if number < 0:
        raise argparse.ArgumentTypeError("minutes cannot be negative")
    return number * 60


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agentops ci-wake",
        description="Wait for CI runs, then wake the agent session that waits on them. "
                    "In a Codex session it detaches and queues a message into the thread "
                    "when the runs finish; elsewhere it waits and prints the result.",
        epilog="examples:\n"
               "  agentops ci-wake                       # CI of HEAD on origin\n"
               "  agentops ci-wake --pr 477\n"
               "  agentops ci-wake --repo forgejo:bayleaf/vuoro-cloud --run 2868 --run 2870\n"
               "  agentops ci-wake --list\n"
               "  agentops ci-wake guard < stop-hook.json   # the Stop hook; see the module doc",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", help="forgejo:OWNER/NAME, github:OWNER/NAME or a remote URL "
                                  "(default: origin of the current directory)")
    sel = p.add_mutually_exclusive_group()
    sel.add_argument("--sha", help="wait for the CI of this commit (default: HEAD)")
    sel.add_argument("--pr", type=int, help="wait for the CI of this pull request's head")
    sel.add_argument("--run", action="append", metavar="ID", help="wait for this run (repeatable)")
    p.add_argument("--wake-codex", metavar="THREAD",
                   help="Codex thread to wake (default: $CODEX_THREAD_ID unless --foreground)")
    p.add_argument("--foreground", action="store_true",
                   help="wait here instead of detaching; print the result")
    p.add_argument("--timeout", type=minutes, default=6 * 3600, metavar="MIN",
                   help="give up after this many minutes (default 360)")
    p.add_argument("--queue-alert", type=minutes, default=30 * 60, metavar="MIN",
                   help="send one interim message when a run is queued this long; 0 never "
                        "(default 30)")
    p.add_argument("--forgejo-url", default=os.environ.get("AGENTOPS_FORGEJO_URL", FORGEJO_URL))
    p.add_argument("--list", action="store_true", help="show this login's waiters and exit")
    p.add_argument("--unit-name", help=argparse.SUPPRESS)
    p.add_argument("--label", help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["guard"]:
        return supervised(lambda: guard(sys.stdin, sys.stdout))
    args = parser().parse_args(argv)
    if args.list:
        return list_waiters()

    kind, slug = parse_repo(args.repo or origin_repo())
    read = forgejo_reader(args.forgejo_url.rstrip("/"), slug) if kind == "forgejo" \
        else github_reader(slug)
    forge = Forge(kind, slug, read)

    settings = Settings(timeout=args.timeout, queue_alert=args.queue_alert)
    if args.run:
        ids = [str(int(r)) for r in args.run]
        target = f"{kind}:{slug} run{'s' if len(ids) > 1 else ''} {', '.join(ids)}"
        selector = [x for i in ids for x in ("--run", i)]
        fetch = lambda: sorted((forge.run(i) for i in ids), key=_order)  # noqa: E731
    else:
        if args.pr is not None:
            try:
                sha = forge.pr_head(args.pr)
            except ReadError as exc:
                raise SystemExit(f"ci-wake: {exc}")
            target = f"{kind}:{slug} pull request {args.pr} (head {sha[:8]})"
        else:
            sha = args.sha or _head()
            target = f"{kind}:{slug} commit {sha[:8]}"
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            sha = _resolve(sha)
        selector = ["--sha", sha]
        settings.settle = 90  # a publish or promotion may start after CI ends
        fetch = lambda: forge.runs_for_sha(sha)  # noqa: E731

    target = args.label or target
    thread = args.wake_codex or (None if args.foreground else os.environ.get("CODEX_THREAD_ID"))
    if thread and not args.foreground:
        waiter = ["--repo", f"{kind}:{slug}", *selector, "--label", target,
                  "--timeout", f"{args.timeout / 60:g}", "--queue-alert", f"{args.queue_alert / 60:g}",
                  "--forgejo-url", args.forgejo_url]
        return detach(waiter, thread, slug, target)

    key = args.unit_name or f"pid-{os.getpid()}"
    state = {"key": key, "target": target, "wakes": wakes(thread, os.environ),
             "pid": os.getpid(), "started": time.time(), "updated": time.time(), "runs": [],
             "outcome": None}

    def observe(runs: list[Run]) -> None:
        state.update(updated=time.time(),
                     runs=[{"id": r.id, "workflow": r.workflow, "state": r.state} for r in runs])
        record(key, state)

    record(key, state)
    say = codex_notifier(thread) if thread else print_notifier
    hint = f"Stop it with: systemctl --user stop {args.unit_name}" if args.unit_name else ""
    outcome = wait(fetch, say, target, settings, stop_hint=hint, observe=observe)
    say(outcome.message)
    state.update(updated=time.time(), outcome=outcome.kind)
    record(key, state)
    # A detached waiter has said everything in the message; a failed unit would
    # only alarm whoever lists failed units.
    return 0 if args.unit_name else outcome.code


def _head() -> str:
    proc = subprocess.run(["git", "rev-parse", "HEAD"], text=True, capture_output=True)
    if proc.returncode != 0:
        raise SystemExit("ci-wake: not in a Git checkout; pass --sha, --pr or --run")
    return proc.stdout.strip()


def _resolve(rev: str) -> str:
    proc = subprocess.run(["git", "rev-parse", "--verify", f"{rev}^{{commit}}"], text=True,
                          capture_output=True)
    if proc.returncode != 0:
        raise SystemExit(f"ci-wake: {rev!r} is not a full commit hash here")
    return proc.stdout.strip()


if __name__ == "__main__":
    sys.exit(main())
