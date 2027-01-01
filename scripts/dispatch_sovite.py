"""Submit a synthetic coordinator job or collect it later from its status file."""
from __future__ import annotations

import argparse
import fcntl
import json
import math
from pathlib import Path
import re
import subprocess
import sys

from dispatch_run import RUN_SCHEMA, finish_record, running_record, write_record


def valid_job(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}", value))


TERMINAL = {"done": 0, "failed": 1, "escalated": 3}
# Stderr of `sovite ops submit` that proves this request created no job: a client
# error from the owner, or a local check that stops the CLI before it sends.
REFUSAL = re.compile(r"^(Owner returned HTTP (400|401|403|404|409|413|422|429)\b|SOVITE_[A-Z_]+ |Submit )")


def report(record: dict) -> int:
    print(record.get("result_file") or record["outcome"])
    return TERMINAL[record["outcome"]]


def commit(path: Path, record: dict) -> dict:
    """Write record unless another waiter already recorded a terminal outcome.

    Return the record that the file now holds. The lock is a sidecar file
    because write_record replaces the status file itself.
    """
    with path.with_name(f".{path.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = json.loads(path.read_text())
        if current.get("outcome") in TERMINAL:
            return current
        write_record(path, record)
        return record


def refuse(path: Path, record: dict, reason: str) -> int:
    record.update(sovite_state="not-submitted")
    finish_record(record, "failed", 1, reason)
    write_record(path, record)
    print(f"Submission refused: {reason}", file=sys.stderr)
    return 1


def submit(args: argparse.Namespace) -> int:
    path = args.status_file
    path.parent.mkdir(parents=True, exist_ok=True)
    # Reserve the name before submitting. If interrupted, the caller can recover
    # with the same occurrence key and input using a fresh status path.
    path.touch(mode=0o600, exist_ok=False)
    record = running_record("sovite", grant=args.grant, idempotency_key=args.idempotency_key,
                            sovite_state="submission-unconfirmed")
    write_record(path, record)
    try:
        result = subprocess.run(["sovite", "ops", "submit", "--grant", args.grant,
                                 "--input-file", args.input_file, "--input-class", args.input_class,
                                 "--idempotency-key", args.idempotency_key],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, errors="replace")
    except OSError as exc:
        return refuse(path, record, f"could not start sovite: {exc.strerror}")
    sys.stderr.write(result.stderr)
    lines = result.stderr.strip().splitlines()
    reason = lines[-1] if lines else ""
    # Exit 2 is a usage error, raised before anything is sent.
    if result.returncode == 2 or (result.returncode == 1 and REFUSAL.match(reason)):
        return refuse(path, record, reason or "sovite rejected the command line")
    job = result.stdout.strip()
    if result.returncode or not valid_job(job):
        print("Submission unconfirmed. Reconcile using the original idempotency key.", file=sys.stderr)
        return 5
    record.update(job_id=job, sovite_state="submitted")
    write_record(path, record)
    print(job)
    return 0


def wait(args: argparse.Namespace) -> int:
    path = args.status_file
    record = json.loads(path.read_text())
    if (not isinstance(record, dict) or record.get("schema") != RUN_SCHEMA
            or record.get("worker") != "sovite"):
        raise ValueError("expected a Sovite dispatch status file")
    outcome = record.get("outcome")
    # A refused submit is terminal and has no job ID.
    if outcome in TERMINAL:
        return report(record)
    if not valid_job(record.get("job_id")):
        raise ValueError("expected a submitted Sovite dispatch status file")
    if outcome != "running":
        raise ValueError("invalid dispatch outcome")

    job = record["job_id"]
    code = subprocess.run(["sovite", "ops", "wait", job, "--timeout", str(args.timeout)],
                          stdout=subprocess.DEVNULL).returncode
    if code == 0:
        result = subprocess.run(["sovite", "ops", "result", job, "--output", args.output])
        if result.returncode or not args.output.is_file():
            record.update(sovite_state="result-unavailable")
            code = 2 if result.returncode == 2 else 5
        else:
            record.update(sovite_state="completed", result_file=str(args.output.absolute()))
            finish_record(record, "done", 0)
    elif code == 1:
        record.update(sovite_state="failed-or-cancelled")
        finish_record(record, "failed", code, "Sovite job failed or was cancelled")
    elif code == 3:
        record.update(sovite_state="blocked-or-uncertain")
        finish_record(record, "escalated", code, reason="Sovite job blocked or outcome uncertain")
    elif code == 2:
        return code
    elif code == 4:
        record.update(sovite_state="unfinished")
    else:
        record.update(sovite_state="indeterminate")
        code = 5
    saved = commit(path, record)
    if saved["outcome"] in TERMINAL:
        return report(saved)
    print(saved["sovite_state"])
    return code


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="agentops dispatch sovite", description=__doc__,
        epilog="Wait exits 0 on success, 1 on failure, 2 for usage, 3 for escalation, "
               "4 if unfinished or 5 if unconfirmed. Retry wait with the same status file for 4 or 5. "
               "Submit exits 0 when accepted, 1 when refused or not started and 5 when unconfirmed.",
    )
    actions = parser.add_subparsers(required=True)
    start = actions.add_parser("submit", help="submit and return the job ID")
    start.set_defaults(action=submit)
    start.add_argument("--grant", required=True, help="installed synthetic coordinator grant")
    start.add_argument("--input-class", required=True)
    start.add_argument("--input-file", required=True, type=Path)
    start.add_argument("--idempotency-key", required=True)
    collect = actions.add_parser("wait", help="wait for a saved job and download its verified result")
    collect.set_defaults(action=wait)
    collect.add_argument("--output", type=Path, required=True, help="new file for the private result")
    collect.add_argument("--timeout", type=float, default=300)
    for command in (start, collect):
        command.add_argument("--status-file", type=Path, required=True)
    args = parser.parse_args()
    if args.action == wait and (not math.isfinite(args.timeout) or args.timeout < 0):
        parser.error("--timeout must be finite and non-negative")
    try:
        return args.action(args)
    except ValueError as exc:
        parser.error(str(exc))
    except OSError as exc:
        print(f"agentops dispatch sovite: {exc}", file=sys.stderr)
        return 5


if __name__ == "__main__":
    raise SystemExit(main())
