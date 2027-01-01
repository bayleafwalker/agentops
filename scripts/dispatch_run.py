#!/usr/bin/env python3
"""Run a native worker in a worktree and persist a coordinator-readable result."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

SCRIPT_DIR = str(Path(__file__).resolve().parent)
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from audit_model_routing import codex_refusal  # noqa: E402
import launch_skills  # noqa: E402  (path line above)
import skill_boundary  # noqa: E402
from opencode_binary import host_opencode  # noqa: E402


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def safe_tail(text: str, limit: int = 4000) -> str:
    patterns = (
        r"(?i)((?:authorization\s*:\s*)\w+\s+)\S+",
        r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+",
        r"(?im)((?:api[_-]?key|access[_-]?key|secret|password|token|authorization)\s*:\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\n]*)",
        r"(?i)((?:api[_-]?key|access[_-]?key|secret|password|token|authorization)\s*=\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;]+)",
        r"(?i)([\"'](?:api[_-]?key|access[_-]?key|secret|password|token|authorization)[\"']\s*:\s*[\"'])((?:\\.|[^\"\\])*)([\"'])",
        r"(?ims)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|vuo_[A-Za-z0-9_-]{20,})\b",
        r"\bAKIA[0-9A-Z]{16}\b", r"\b(?:sk|sk-ant|sk-proj)-[A-Za-z0-9_-]{20,}\b",
        r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
    )
    for pattern in patterns:
        text = re.sub(pattern, lambda m: ((m.group(1) if m.lastindex else "") + "[REDACTED]" + (m.group(3) if m.lastindex and m.lastindex >= 3 else "")), text)
    return text[-limit:]


def git(cwd: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


EPILOG = """\
Examples:
  agentops dispatch run --worker codex --model gpt-6-luna --worktree ../wt-x \\
      --status-file /tmp/x.json "Outcome and acceptance criteria"
  agentops dispatch run --dry-run --worker opencode --data-boundary-attested \\
      --model opencode-go/deepseek-v4.1-flash --worktree ../wt-x --status-file /tmp/x.json "..."

Status file: --status-file receives an agentops-dispatch-run/v1 JSON record, written as
`running` at launch and replaced atomically with the final record. Fields: schema,
outcome (running|done|failed|escalated), exit_code, branch, base_sha (HEAD at launch), head_sha and dirty
(at the end; at launch while running),
final_message_tail, escalation_reason, started_at, ended_at, model, worker, skills.
Skills: a repository skill that was changed, dropped or added since the branch left the remote
default branch stops the launch. The message names it and the --accept-skill flag that allows it.
Exit status: the worker's own code (0 done or escalated), 2 usage, changed skills or unusable
worker CLI.
--dry-run checks that the worktree is a git worktree, the worker CLI is on PATH and supports the
flags needed, and the model id is well-formed (not that it exists or is routed); it prints the
command and starts nothing."""


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agentops dispatch run", description=__doc__, epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--worktree", required=True, type=Path)
    p.add_argument("--model", required=True, help="explicit provider model ID (caller validates against model-routing.json)")
    p.add_argument("--status-file", required=True, type=Path)
    p.add_argument("--worker", required=True, choices=("codex", "opencode"))
    p.add_argument("--timeout", type=float, default=3600, help="worker timeout in seconds (default: 3600)")
    p.add_argument("--kill-grace", type=float, default=5, help="seconds to wait after SIGTERM before SIGKILL (default: 5; 0 disables grace; maximum: 300)")
    p.add_argument("--data-boundary-attested", action="store_true", help="attest OpenCode input meets external-provider boundary")
    launch_skills.add_arguments(p)
    p.add_argument("--dry-run", action="store_true",
                   help="validate worktree, worker CLI and model id syntax; print the resolved command; start nothing")
    p.add_argument("prompt", help="bounded worker outcome and acceptance criteria")
    return p


def validate_cli(worker: str, executable: str) -> tuple[list[str], str | None]:
    try:
        result = subprocess.run([executable, "exec" if worker == "codex" else "run", "--help"], text=True, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], f"cannot validate {worker} CLI flags: {exc}"
    help_text = result.stdout + result.stderr
    if result.returncode != 0:
        return [], f"cannot validate {worker} CLI flags (help exited {result.returncode})"
    tokens = set(re.findall(r"(?<![\w-])--?[A-Za-z][\w-]*", help_text))
    required = {"--model"}
    command = [executable, "exec", "-s", "workspace-write", "--model"] if worker == "codex" else [executable, "run", "--format", "json", "--model"]
    if worker == "codex":
        required |= {"-s", "--output-last-message"}
    else:
        required.add("--format")
    missing = sorted(required - tokens)
    if missing:
        return [], f"{worker} CLI does not advertise required flags: {', '.join(missing)}"
    return command, None


RUN_SCHEMA = "agentops-dispatch-run/v1"


def running_record(worker: str, **fields) -> dict:
    record = dict(schema=RUN_SCHEMA, outcome="running", exit_code=None, branch=None,
                  base_sha=None, head_sha=None, dirty=None, final_message_tail="",
                  escalation_reason=None, started_at=now(), ended_at=None,
                  model=None, worker=worker, skills=None)
    record.update(fields)
    return record


def finish_record(record: dict, outcome: str, code: int, final: str = "", reason: str | None = None) -> None:
    record.update(outcome=outcome, exit_code=code, final_message_tail=safe_tail(final),
                  escalation_reason=safe_tail(reason, 1000) if outcome == "escalated" and reason else None,
                  ended_at=now())


def write_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def opencode_final(stdout: str) -> str:
    parts = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict) and event.get("type") == "text":
            part = event.get("part") or {}
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
    # OpenCode's JSON text events do not identify assistant-message boundaries;
    # treat their ordered text parts as one final response.
    return "\n".join(parts)


def read_tail(path: Path, limit: int = 8 * 1024 * 1024) -> str:
    """Read only the end of a worker output file, where its final message lives."""
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(max(0, size - limit))
        data = stream.read(limit)
    return data.decode("utf-8", errors="replace")


def escalation(final: str) -> tuple[bool, str | None]:
    cleaned = [re.sub(r"[*`]", "", line).strip().lstrip("#").strip() for line in final.splitlines()]
    cleaned = [re.sub(r"^_+|_+$", "", re.sub(r"^_*(DISPATCH_OUTCOME|ESCALATION_REASON)_*\s*:", r"\1:", line, flags=re.I)) for line in cleaned]
    cleaned = [re.sub(r":\s*_+([^_\s]+)_*", r": \1", line) for line in cleaned]
    marker = any(re.fullmatch(r"[-+> ]*DISPATCH_OUTCOME\s*:\s*ESCALATED[.,;:!? ]*", line, re.I) for line in cleaned)
    reason = next((m.group(1).strip(" .,;:!?") for line in cleaned
                   if (m := re.fullmatch(r"[-+> ]*ESCALATION_REASON\s*:\s*(.+?)\s*[.,;:!? ]*", line, re.I))), None)
    return marker, reason


def main(argv: list[str] | None = None) -> int:
    # Inherited from a git hook or alias, these would point the worker's git at the caller's repository.
    for name in skill_boundary.GIT_REPOSITORY_ENV:
        if not name.startswith("GIT_CONFIG"):  # settings, such as a credential helper, stay
            os.environ.pop(name, None)
    script_mode = argv is None
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["run"]:
        argv = argv[1:]
    args = parser().parse_args(argv)
    if args.worker == "codex" and (reason := codex_refusal(args.model)):
        parser().error(reason)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser().error("--timeout must be finite and positive")
    if not math.isfinite(args.kill_grace) or not 0 <= args.kill_grace <= 300:
        parser().error("--kill-grace must be finite and between 0 and 300 seconds")
    worktree, status_path = args.worktree.resolve(), args.status_file.resolve()
    if args.worker == "opencode" and not args.data_boundary_attested:
        parser().error("OpenCode requires --data-boundary-attested after checking the external-provider data boundary")
    if not worktree.is_dir() or not git(worktree, "rev-parse", "--show-toplevel"):
        parser().error(f"--worktree is not a readable git worktree: {worktree}")
    executable = shutil.which(host_opencode() if args.worker == "opencode" else args.worker)
    command, problem = validate_cli(args.worker, executable) if executable else ([], f"{args.worker} CLI not found on PATH")
    if problem:
        print(f"agentops dispatch run: {problem}", file=sys.stderr)
        return 2
    if not re.fullmatch(r"[\w.:/@+-]+", args.model):
        parser().error(f"--model is not a plausible model id: {args.model!r}")
    try:
        skills = launch_skills.check(worktree, base=args.skills_base, accept=args.accept_skill)
    except launch_skills.SkillsChanged as exc:
        print(f"agentops dispatch run: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        tail = ["--output-last-message", "<temp file>"] if args.worker == "codex" else []
        shown = [*command, args.model, *tail, "--", f"<prompt: {len(args.prompt)} chars>"]
        print(f"dry run: nothing started, no status file written\n  worktree: {worktree} "
              f"(branch {git(worktree, 'branch', '--show-current') or 'detached'})\n"
              f"  skills:   {skills['compared']} compared with the reviewed version, {len(skills['accepted'])} accepted changes\n"
              f"  status:   {status_path}\n  command:  {' '.join(shown)}\n  timeout:  {args.timeout:g}s")
        print("next: rerun without --dry-run to launch", file=sys.stderr)
        return 0
    head = git(worktree, "rev-parse", "HEAD")
    record = running_record(args.worker, model=args.model, skills=skills, base_sha=head, head_sha=head,
                            branch=git(worktree, "branch", "--show-current"),
                            dirty=bool(git(worktree, "status", "--porcelain")))
    # Block termination signals while installing the handler. Restore the mask
    # before writing the running record; the handler records delivery only.
    blocked = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
    pending_signal = None
    signal_count = 0
    finalized = False
    terminal_write_failed = False
    def on_term(signum, frame):
        nonlocal pending_signal, signal_count
        signal_count += 1
        if pending_signal is None:
            pending_signal = signum

    previous_handlers = {}
    try:
        for sig in blocked:
            previous_handlers[sig] = signal.signal(sig, on_term)
    except BaseException:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        raise
    signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    temp_dir = None
    temp_path = None
    stdout_path = None
    stderr_path = None
    proc = None

    class _DispatchInterrupted(Exception):
        pass

    def finish(outcome: str, code: int, final: str = "", reason: str | None = None) -> bool:
        nonlocal finalized, terminal_write_failed
        if finalized:
            return False
        # The worker commits during the run: report where it left the worktree, not where it started.
        try:
            record.update(branch=git(worktree, "branch", "--show-current"), head_sha=git(worktree, "rev-parse", "HEAD"),
                          dirty=bool(git(worktree, "status", "--porcelain")))
        except Exception:
            pass
        finish_record(record, outcome, code, final, reason)
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
        try:
            try:
                write_record(status_path, record)
                finalized = True
            except Exception as exc:
                finalized = True
                terminal_write_failed = True
                record.update(outcome="failed" if code == 0 else outcome,
                              exit_code=code or 1,
                              final_message_tail=f"terminal status write failed: {type(exc).__name__}",
                              escalation_reason=(record.get("escalation_reason") if outcome == "escalated" and code != 0 else None), ended_at=now())
                try:
                    fallback = status_path.with_name(status_path.name + ".fallback.json")
                    write_record(fallback, record)
                    print(f"agentops dispatch run: terminal record write failed; fallback written to {fallback}", file=sys.stderr)
                except Exception:
                    print(f"agentops dispatch run: terminal record write failed ({type(exc).__name__}); fallback write failed", file=sys.stderr)
        finally:
            # Discard signals queued during the atomic terminal commit. Its
            # outcome is already authoritative and must agree with our exit.
            for sig in blocked:
                try:
                    signal.sigtimedwait({sig}, 0)
                except (AttributeError, OSError):
                    pass
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        return True

    def kill_group(sig=signal.SIGKILL) -> None:
        if proc:
            while True:
                try:
                    os.killpg(proc.pid, sig)
                    break
                except InterruptedError:
                    continue
                except (ProcessLookupError, PermissionError):
                    break

    def bounded_drain() -> tuple[str, str]:
        if not stdout_path or not stderr_path:
            return "", ""
        return read_tail(stdout_path), read_tail(stderr_path)

    def terminate_group() -> None:
        kill_group(signal.SIGTERM)
        deadline = time.monotonic() + args.kill_grace
        while proc and signal_count < 2 and time.monotonic() < deadline:
            # Reap the session leader; otherwise its zombie keeps killpg(pgid, 0) succeeding.
            proc.poll()
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                break
            except InterruptedError:
                continue
            except PermissionError:
                pass
            time.sleep(min(0.02, max(0, deadline - time.monotonic())))
        kill_group(signal.SIGKILL)
        if proc:
            while True:
                try:
                    proc.wait()
                    break
                except InterruptedError:
                    continue

    try:
        write_record(status_path, record)
        if pending_signal is not None:
            raise _DispatchInterrupted
        temp_dir = tempfile.TemporaryDirectory(prefix="agentops-dispatch-")
        private_dir = Path(temp_dir.name)
        stdout_path, stderr_path = private_dir / "stdout", private_dir / "stderr"
        stdout_path.touch(mode=0o600)
        stderr_path.touch(mode=0o600)
        if args.worker == "codex":
            temp_path = str(private_dir / "final-message")
            fd = os.open(temp_path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
            command += [args.model, "--output-last-message", temp_path, "--", args.prompt]
        else:
            command += [args.model, "--", args.prompt]
        with stdout_path.open("wb") as stdout_file, stderr_path.open("wb") as stderr_file:
            if pending_signal is not None:
                raise _DispatchInterrupted
            proc = subprocess.Popen(command, cwd=worktree, stdin=subprocess.DEVNULL,
                                    stdout=stdout_file, stderr=stderr_file, start_new_session=True,
                                    close_fds=True)
        if pending_signal is not None:
            raise _DispatchInterrupted
        try:
            deadline = time.monotonic() + args.timeout
            while proc.poll() is None and pending_signal is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, args.timeout)
                try:
                    proc.wait(timeout=min(0.05, remaining))
                except subprocess.TimeoutExpired:
                    continue
            if pending_signal is not None:
                raise _DispatchInterrupted
            code = proc.returncode
            stdout, stderr = bounded_drain()
            kill_group()
        except subprocess.TimeoutExpired:
            terminate_group()
            stdout, stderr = bounded_drain()
            code = 124
            stdout += "\nDISPATCH_TIMEOUT: worker exceeded --timeout\n"
        if code < 0:
            code = 128 + abs(code)
        if args.worker == "codex" and temp_path and os.path.exists(temp_path):
            final = read_tail(Path(temp_path))
        elif args.worker == "opencode":
            final = opencode_final(stdout or "")
        else:
            final = ""
        marker, reason = escalation(final)
        if pending_signal is not None:
            raise _DispatchInterrupted
        if marker:
            finish("escalated", code, final, reason)
            result_code = 0
        elif code == 0:
            finish("done", code, final)
            result_code = 0
        else:
            finish("failed", code, final)
            result_code = code
        # A native CLI's stdout is not a worker-result channel.  It can include
        # harness startup hooks and other ambient diagnostics before the final
        # assistant message.  The coordinator handoff must therefore use the
        # same bounded, redacted result that is committed to the status record,
        # rather than replaying the whole captured transcript.
        try:
            handoff = safe_tail(final)
            print(handoff, end="\n" if handoff else "")
            # Text streams may buffer the write and raise only while flushing
            # during interpreter shutdown, after this try block has returned.
            if sys.stdout is not None:  # fd 1 closed at start: nothing to flush
                sys.stdout.flush()
        except OSError:
            # The worker result is already committed; a consumer closing the
            # presentation pipe must not turn a successful run into exit 120.
            try:
                stdout_fd = sys.stdout.fileno()
                null_fd = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(null_fd, stdout_fd)
                finally:
                    # A closed stdout can make open() return fd 1 itself.
                    if null_fd != stdout_fd:
                        os.close(null_fd)
                sys.stdout = open(os.devnull, "w")
            except (OSError, ValueError, AttributeError):
                # Also detach Python's stream if fileno/dup2 is unavailable,
                # so interpreter shutdown cannot retry the broken flush.
                try:
                    sys.stdout = open(os.devnull, "w")
                except OSError:
                    pass
        if not terminal_write_failed:
            print(f"agentops dispatch run: {record['outcome']}; status: {status_path}", file=sys.stderr)
        if terminal_write_failed:
            return record["exit_code"]
        return result_code or (1 if record["outcome"] == "failed" else 0)
    except _DispatchInterrupted:
        sig = pending_signal or signal.SIGTERM
        terminate_group()
        finish("failed", 128 + sig, "worker killed by signal")
        return 128 + sig
    except OSError as exc:
        terminate_group()
        code = 128 + pending_signal if pending_signal is not None else 127
        finish("failed", code, f"dispatch runtime error: {type(exc).__name__}")
        return code
    except Exception as exc:
        terminate_group()
        code = 128 + pending_signal if pending_signal is not None else 1
        finish("failed", code, f"dispatch runtime error: {type(exc).__name__}")
        if not terminal_write_failed:
            print(f"agentops dispatch run: unexpected error: {type(exc).__name__}", file=sys.stderr)
        return code
    finally:
        if script_mode and finalized:
            # Keep the committed exit code authoritative until the process exits.
            for sig in blocked:
                signal.signal(sig, signal.SIG_IGN)
            signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
        else:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
        if temp_dir:
            temp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
