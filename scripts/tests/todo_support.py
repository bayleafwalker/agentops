"""An in-memory owner with the lifecycle rules of `operator-request/v1`, and invented entries.

It mirrors the refusals of Sprintctl's operator_request_pg.py that `agentops todo` depends on.
"""
from __future__ import annotations

import copy
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from operator_todo.store import StoreError, Unreachable

ACTIONS = """
schema = "agentops-todo-actions/v1"

[actions.water-plants]
effect = "Opens the valve of one plant bed for a few minutes."
way_back = "None needed; the valve closes by itself."
check = ["python3", "@/scripts/bed.py", "is-wet", "{bed}"]
auto_check = true
run = ["python3", "@/scripts/bed.py", "water", "{bed}", "--minutes={minutes}"]

[actions.water-plants.params.bed]
type = "choice"
values = ["herbs", "roses"]

[actions.water-plants.params.minutes]
type = "integer"
min = 1
max = 10

[actions.hang-sign]
effect = "Looks whether the camera sees the sign."
way_back = "Take the sign down."
check = ["python3", "@/scripts/bed.py", "is-wet", "sign"]
"""
SCRIPT = """
import pathlib, sys
state = pathlib.Path(BEDS) / sys.argv[2]
if sys.argv[1] == "is-wet":
    print(f"{sys.argv[2]}: soil is wet" if state.exists() else f"{sys.argv[2]}: soil is dry")
    sys.exit(0 if state.exists() else 10)
if (state.parent / "no-water").exists():
    print("no water pressure"); sys.exit(4)
print(f"watering {sys.argv[2]} {sys.argv[3]}"); state.touch()
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


def garden(base: Path) -> Path:
    """A server repository with reviewed actions, and a checkout of it under `workspace`."""
    server, checkout = base / "server" / "garden.git", base / "workspace" / "garden"
    server.mkdir(parents=True)
    git(server, "init", "-q", "--bare", "-b", "main")
    checkout.mkdir(parents=True)
    git(checkout, "init", "-q", "-b", "main")
    (checkout / ".agentops").mkdir()
    (checkout / "scripts").mkdir()
    (checkout / ".agentops" / "todo-actions.toml").write_text(ACTIONS)
    (checkout / "scripts" / "bed.py").write_text(SCRIPT.replace("BEDS", repr(str(base / "bed"))))
    git(checkout, "remote", "add", "origin", str(server))
    push(checkout)
    return checkout


def push(checkout: Path) -> None:
    git(checkout, "add", "-A")
    git(checkout, "commit", "-q", "-m", "change")
    git(checkout, "push", "-q", "origin", "main")


def entry(**over):
    doc = {
        "key": "water-the-herbs", "title": "Water the herb bed", "why": "The pump needs someone at home.",
        "kind": "hands", "minutes": 5, "waiting": "Planting the basil.", "items": [7],
        "where": {"host": "garden-pi", "directory": "-"},
        "action": {"repo": "garden", "id": "water-plants", "params": {"bed": "herbs", "minutes": 3}},
        "precondition": {"check": "Read the soil sensor", "result": "dry",
                         "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        "expected": "The sensor says wet.", "way_back": "None needed.",
        "no_routine": "No timer waters this bed.",
    }
    doc.update(over)
    doc.setdefault("done_when", {"action_check": True} if doc["action"] else {"cannot_check": "No sensor sees it."})
    return {k: v for k, v in doc.items() if v is not None}


class FakeOwner:
    def __init__(self, *, may_approve: bool = False) -> None:
        self.requests: dict[str, dict] = {}
        self.history: dict[str, list[dict]] = {}
        self.item_revision: dict[int, int] = {}
        self.may_approve, self.down = may_approve, False
        self.calls: list[str] = []
        self.offset = timedelta()

    def now(self) -> datetime:
        return datetime.now(timezone.utc) + self.offset

    def _time(self) -> str:
        return self.now().isoformat()

    def __call__(self, operation: str, args: dict):
        if self.down:
            raise Unreachable("owner-transport-failed", "no route")
        args = copy.deepcopy(args)
        self.calls.append(operation)
        return copy.deepcopy(getattr(self, "_" + operation.replace("-", "_"))(args))

    def _snapshot(self, row: dict) -> dict:
        deps = [{**d, "current_work_revision": str(self.item_revision.get(d["work_item_id"], 1)),
                 "source_changed": d["work_revision"] != str(self.item_revision.get(d["work_item_id"], 1))}
                for d in row["dependants"]]
        fresh = datetime.fromisoformat(row["packet"]["blocker"]["fresh_until"].replace("Z", "+00:00")) > self.now()
        return {**{k: v for k, v in row.items() if k != "material"}, "dependants": deps,
                "freshness": "current" if fresh else "needs-refresh"}

    def _current(self, row: dict) -> bool:
        snap = self._snapshot(row)
        active = [d for d in snap["dependants"] if d["state"] == "active"]
        return snap["freshness"] == "current" and bool(active) and not any(d["source_changed"] for d in active)

    def _get(self, args):
        if args["request_id"] not in self.requests:
            raise StoreError("not-found")
        return self._snapshot(self.requests[args["request_id"]])

    def _list(self, args):
        rows = [r for k, r in sorted(self.requests.items())
                if r["state"] == args.get("state", r["state"]) and k > args.get("after_request_id", "")][:args["limit"]]
        return {"requests": [self._snapshot(r) for r in rows],
                "next_after_request_id": rows[-1]["request_id"] if rows else None}

    def _events(self, args):
        rows = [e for e in self.history[args["request_id"]] if e["revision"] > args["after_revision"]][:args["limit"]]
        return {"request_id": args["request_id"], "events": rows,
                "next_after_revision": rows[-1]["revision"] if rows else args["after_revision"]}

    def _attention(self, args):
        row = self.requests[args["request_id"]]
        last = next((e for e in reversed(self.history[row["request_id"]]) if e["action"] == "deferred"), None)
        review, deferral = "review", None
        if last:
            deferral = {**last["details"]["trigger"], "set_revision": last["revision"], "recorded_at": last["recorded_at"]}
            until = datetime.fromisoformat(deferral["until"].replace("Z", "+00:00"))
            if last["revision"] == row["revision"] and until > self.now():
                review = "deferred"
        if not self._current(row):
            review = "needs-refresh"
        return {"request_id": row["request_id"], "request_revision": row["revision"], "review": review,
                "deferral": deferral}

    def _bump(self, row: dict, action: str, details: dict) -> dict:
        row["revision"] += 1
        row["updated_at"] = self._time()
        self.history[row["request_id"]].append({"request_id": row["request_id"], "revision": row["revision"],
                                                "action": action, "actor": "p", "details": details,
                                                "recorded_at": self._time()})
        return {"request_id": row["request_id"], "revision": row["revision"], "replayed": False}

    def _locked(self, args: dict, *states: str) -> dict:
        row = self.requests.get(args["request_id"])
        if row is None:
            raise StoreError("not-found")
        if row["revision"] != args["expected_revision"]:
            raise StoreError("revision-conflict")
        if row["state"] not in states:
            raise StoreError("request-not-open")
        return row

    def _link(self, dep: dict) -> dict:
        return {"work_item_id": dep["work_item_id"], "session_id": dep["session_id"], "runtime_id": None,
                "state": "active", "work_revision": str(self.item_revision.get(dep["work_item_id"], 1))}

    def _publish(self, args):
        if args["request_id"] in self.requests:
            raise StoreError("request-id-conflict")
        assert args["dependants"]
        self.requests[args["request_id"]] = {
            "request_id": args["request_id"], "revision": 0, "state": "open", "packet": args["packet"],
            "dependants": [self._link(d) for d in args["dependants"]], "created_at": self._time(), "updated_at": ""}
        self.history[args["request_id"]] = []
        return self._bump(self.requests[args["request_id"]], "published", {})

    def _steps_of(self, row: dict) -> dict[str, str]:
        found: dict[str, str] = {}
        for event in self.history[row["request_id"]]:
            for step in event["details"].get("changed_steps", []):
                found.pop(step, None)
            if event["action"] == "step-progress":
                found[event["details"]["step_id"]] = event["details"]["status"]
        return found

    def _revise(self, args):
        row = self._locked(args, "open", "reported-performed", "verifying")
        old = {s["step_id"]: s["instruction"] for s in row["packet"]["procedure"]["steps"]}
        new = {s["step_id"]: s["instruction"] for s in args["packet"]["procedure"]["steps"]}
        moved = row["packet"]["execution"] != args["packet"]["execution"]
        if (old != new or moved) and any(s != "completed" for s in self._steps_of(row).values()):
            raise StoreError("step-unsettled")
        row["packet"], row["state"] = args["packet"], "open"
        return self._bump(row, "revised", {"changed_steps": [k for k in new if k in old and (moved or old[k] != new[k])]})

    def _dependent_add(self, args):
        row = self._locked(args, "open")
        row["dependants"].append(self._link(args["dependant"]))
        return self._bump(row, "dependant-added", {})

    def _dependent_withdraw(self, args):
        row = self._locked(args, "open")
        for dep in row["dependants"]:
            if (dep["work_item_id"], dep["session_id"], dep["state"]) == (args["work_item_id"], args["session_id"], "active"):
                dep["state"] = "withdrawn"
                break
        else:
            raise StoreError("dependant-not-active")
        if all(d["state"] == "withdrawn" for d in row["dependants"]):
            row["state"] = "withdrawn"
        return self._bump(row, "dependant-withdrawn", {})

    def _progress(self, args):
        row = self._locked(args, "open", "reported-performed", "verifying")
        if not any((d["work_item_id"], d["session_id"], d["state"]) == (args["work_item_id"], args["session_id"], "active")
                   for d in row["dependants"]):
            raise StoreError("dependant-not-active")
        before, status = self._steps_of(row).get(args["step_id"]), args["status"]
        if before is not None:
            if status == "in-progress" and before != "blocked":
                raise StoreError("step-already-owned")
            if before == "completed" or before == status or (before == "uncertain" and status != "completed"):
                raise StoreError("step-transition-refused")
        if status == "in-progress" and (row["state"] != "open" or not self._current(row)):
            raise StoreError("request-needs-refresh")
        return self._bump(row, "step-progress", {k: args[k] for k in ("step_id", "status", "note")})

    def _report_performed(self, args):
        row = self._locked(args, "open")
        row["state"] = "reported-performed"
        return self._bump(row, "performed-reported", {"outcome": args["outcome"], "note": args["note"]})

    def _attest(self, args):
        if not self.may_approve:
            raise StoreError("scope-missing")
        row = self._locked(args, "reported-performed", "verifying")
        row["state"] = "resolved"
        return self._bump(row, "resolved-human-attestation", {"statement": args["statement"]})

    def _decline(self, args):
        if not self.may_approve:
            raise StoreError("scope-missing")
        row = self._locked(args, "open", "reported-performed", "verifying")
        row["state"] = "declined"
        return self._bump(row, "declined", {"reason": args["reason"]})

    def _defer(self, args):
        row = self._locked(args, "open")
        if not self._current(row):
            raise StoreError("request-needs-refresh")
        return self._bump(row, "deferred", {"trigger": args["trigger"]})
