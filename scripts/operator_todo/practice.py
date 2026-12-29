"""The real pages on a throwaway list, to try the keys: nothing is recorded, run or copied.

The list lives in memory and in a temporary directory. Every place where the pages would
run a command or a check, or use the clipboard, is replaced here.
"""
from __future__ import annotations

import copy
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import lane, pages, screen, settled, text
from .actions import Library, Outcome, Ready
from .entry import Entry, from_input
from .screen import bold, command_rows
from .store import Store, StoreError, Unreachable

LABEL = "PRACTICE: a throwaway list. Nothing is recorded, run or copied."


class Stage(screen.Terminal):
    """The real terminal with the label on top of every page."""

    @property
    def size(self) -> os.terminal_size:
        real = super().size
        return os.terminal_size((real.columns, max(real.lines - len(self._label(real.columns)), 1)))

    def above(self) -> list[str]:
        return self._label(super().size.columns)

    @staticmethod
    def _label(columns: int) -> list[str]:
        return [bold(row) for row in text.wrap(LABEL, max(min(columns, 100), 30))]

    def copy(self, value: str) -> str:
        return "PRACTICE: not copied. The user would now have it on the clipboard."


class Pretend(pages.Menu):
    """Instead of running a command: how should it end?"""

    def __init__(self, app: screen.App, command: str, folder: object, name: str) -> None:
        super().__init__(app)
        self.command, self.folder, self.name = command, folder, name
        self.ending = (1, "PRACTICE: made-up output of a failure")

    def question(self) -> str:
        return f"PRACTICE: {self.name} is not run. How should it end?"

    def options(self) -> list[tuple[int, str, str]]:
        return [(1, "it worked", ""), (2, "it failed", ""), (3, "it worked and printed something", "")]

    def after(self) -> list[str]:
        return [*command_rows(self.command, self.width, "This would now run"), "in", *screen.foreign_rows(self.folder, self.width)]

    def choose(self, number: int) -> str | None:
        if number == 1:
            self.ending = (0, "")
        elif number == 3:
            output = self.app.words(self.page, "What does it print?", "use it", self.pager)
            if not output:
                return None
            self.ending = (0, output)
        return "done"


class Practice(screen.App):
    worked = False  # how the last action was said to end

    def close_finished(self) -> list[tuple[Entry, str]]:
        return []

    def judge(self, entry: Entry) -> settled.Verdict:
        return settled.Verdict()

    def execute(self, command: str, folder: Path, name: str) -> tuple[int, str]:
        page = Pretend(self, command, folder, name)
        self.show(page)
        return page.ending

    def check(self, ready: Ready, part: str = "check") -> Outcome:
        if part == "ready" or self.worked:
            return Outcome("done", "PRACTICE")
        return Outcome("not-done", "PRACTICE: the check was not run")

    def settle(self, ready: Ready) -> Outcome:
        return Outcome("done", "PRACTICE") if self.worked else Outcome("unknown", "PRACTICE: the check was not run")

    def start_action(self, ready: Ready) -> tuple[int, str]:
        code, _ = self.execute(ready.shown("run"), ready.repo, "The reviewed action")
        self.worked = not code
        return code, ""


def examples() -> list[Entry]:
    common: dict[str, Any] = {
        "minutes": 5, "where": {"host": "-", "directory": "-"}, "way_back": "Close the tap.",
        "precondition": {"check": "Felt the soil", "result": "dry", "checked_at": text.stamp(text.now())},
        "done_when": {"cannot_check": "No sensor in this bed."}, "items": [1]}
    return [from_input({
        **common, "key": "water-the-herbs", "title": "Water the herb bed", "why": "The pump needs someone at home.",
        "kind": "hands", "waiting": "Planting the basil.", "expected": "The soil is dark.",
        "no_routine": "No timer waters this bed.",
        "steps": [{"say": "Make a watering plan.", "run": "echo plan 7", "expect": "A plan number.",
                   "expect_match": "plan [0-9]+", "if_wrong": "It names no plan.",
                   "gives": {"name": "PLAN", "pattern": "plan ([0-9]+)"}},
                  {"say": "Open the tap.", "run": 'echo open --plan "$PLAN"', "expect": "Water at the herbs.",
                   "if_wrong": "Water anywhere else."}]}),
        from_input({
            **common, "key": "choose-a-herb", "title": "Choose what grows beside the basil", "why": "One pot is free.",
            "kind": "decide", "waiting": "Buying the seeds.", "expected": "One herb is chosen.",
            "options": [{"label": "Mint", "outcome": "It grows fast and needs its own pot.", "recommended": True},
                        {"label": "Thyme", "outcome": "It stays small."}]}),
        from_input({
            "key": "plan-the-garden", "title": "Decide together what the garden is for", "kind": "session", "minutes": 45,
            "why": "It is about what you like, which nobody else can say.", "waiting": "The plan for the spring.",
            "ready": "The drawing of the beds.", "expected": "Two or three sentences that a plan can start from.",
            "open": "echo the garden session opens", "items": [1]})]


def practice(found: list[Entry], library: Library, session: str, width: int) -> int:
    """Open the pages, and afterwards tell what the author would read. Without a terminal only show them."""
    with tempfile.TemporaryDirectory(prefix="todo-practice-") as place:
        store = Store(MemoryOwner(), "practice", session, Path(place))
        for entry in found:
            store.put(entry)
        if not screen.is_terminal():
            print(LABEL + "\nThere is no terminal here, so the keys cannot be tried. This is what the user would see.\n")
            for entry in store.load().entries:
                lane.view_entry(store, entry, width)
                print()
            return 0
        code = Practice(store, library, Stage()).run()
        print("\nPRACTICE is over; the throwaway list is gone. `agentops todo results` would now tell the author:\n")
        print("\n".join(lane.result_lines(lane.results(store, text.now() - timedelta(days=1)), width)))
        return code


class MemoryOwner:
    """An in-memory owner with the lifecycle rules of `operator-request/v1`.

    It mirrors the refusals of Sprintctl's operator_request_pg.py that this list depends on.
    """

    def __init__(self, *, may_approve: bool = False) -> None:
        self.requests: dict[str, dict] = {}
        self.history: dict[str, list[dict]] = {}
        self.item_revision: dict[int, int] = {}
        self.may_approve, self.down = may_approve, False
        self.calls: list[str] = []
        self.offset = timedelta()
        self.lock = threading.RLock()

    def now(self) -> datetime:
        return datetime.now(timezone.utc) + self.offset

    def _time(self) -> str:
        return self.now().isoformat()

    def __call__(self, operation: str, args: dict):
        if self.down:
            raise Unreachable("owner-transport-failed", "no route")
        with self.lock:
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

    def _defer_clear(self, args):
        return self._bump(self._locked(args, "open"), "deferral-cleared", {})
