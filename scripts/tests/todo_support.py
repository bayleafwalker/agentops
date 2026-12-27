"""Invented entries and reviewed actions, and the in-memory owner of `agentops todo practice`."""
from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone  # noqa: F401
from pathlib import Path

from operator_todo.practice import MemoryOwner as FakeOwner  # noqa: F401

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
