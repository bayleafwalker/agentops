#!/usr/bin/env python3
"""Hook entry of `agentops undo`: save a repository just before a turn first touches it.

It runs before every tool call that can change files, so it stays small: when nothing new
is touched it reads one file and exits, without Git and without the rest of the tool.

A session file holds the turns of one session and, for each, the folders it touched with
the number of their save point: {"turns": [{"n", "time", "key", "folders": {top: id or null}}],
"current": n or null, "told": [...], "paused": [...]}. null means that saving failed.
"""
import contextlib
import fcntl
import glob
import hashlib
import json
import os
import re
import sys
import time

KEEP_TURNS = 50
FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
READ_ONLY = {"Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch", "TodoWrite", "ToolSearch", "AskUserQuestion", "Agent", "Task"}
ENDS = {"Stop", "StopFailure", "Interrupt", "SessionEnd"}
MAX_TEXT, MAX_WORDS, MAX_MATCHES = 200_000, 3000, 200
QUOTED = re.compile(r'"([^"\n]*)"|\'([^\'\n]*)\'')
WORD = re.compile(r"(?:\\.|[^\s\"'`;|&()<>{}=,\[\]\\])+")
ASSIGNED = re.compile(r"\b([A-Za-z_]\w*)=(\"[^\"]*\"|'[^']*'|[^\s;&|]+)")
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")

# A lone star is mostly a product, a bullet or a patch marker; here it means every file.
EVERYTHING = re.compile(r"\b(?:rm|mv|chmod|chown|sed|for\s+\w+\s+in)\b[^\n;|&]*?\s\*(?=[\s;]|$)")


def root() -> str:
    base = os.environ.get("AGENTOPS_UNDO_HOME")
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return base or os.path.join(state, "agentops", "undo")


# --- Which repositories a tool call can touch ---------------------------------------

def repository(path: str) -> str:
    """The innermost Git working folder around a path that need not exist, or nothing."""
    path = os.path.normpath(path)
    while True:
        inside = os.path.join(path, ".git")
        if os.path.exists(os.path.join(inside, "HEAD")) or os.path.isfile(inside):  # a sandbox may leave an empty one
            return path
        above = os.path.dirname(path)
        if above == path:
            return ""
        path = above


def named(text: str, cwd: str) -> set:
    """Repositories around the paths that a command names.

    Folders named earlier count as starting points for later relative paths, because of
    `cd` and `git -C`. Variables are replaced when the command or the environment sets them.
    """
    text = text[:MAX_TEXT]
    values = dict(os.environ)
    values.update((name, value.strip("\"'")) for name, value in ASSIGNED.findall(text))
    for _ in range(3):
        text = VARIABLE.sub(lambda m: values.get(m[1] or m[2], m[0])[:4096], text)[:MAX_TEXT]
    words = [a or b for a, b in QUOTED.findall(text)] + [re.sub(r"\\(.)", r"\1", w) for w in WORD.findall(text)]
    words += [part for w in words if ":" in w for part in w.split(":")]
    bases, seen, found = [cwd], set() if EVERYTHING.search(text) else {"*"}, set()
    seen |= {"**", "***"}
    for word in words[:MAX_WORDS]:
        word = os.path.expanduser(word) if word.startswith("~") else word
        if not word or word in seen or len(word) > 4096 or "\0" in word:
            continue
        seen.add(word)
        for base in ([""] if word.startswith("/") else bases[-10:]):
            path = os.path.join(base, word)
            if any(c in word for c in "*?") and not os.path.lexists(path):
                matches = []
                with contextlib.suppress(re.error, OSError):
                    for match in glob.iglob(path):
                        matches.append(match)
                        if len(matches) >= MAX_MATCHES:
                            break
            elif os.path.lexists(path) or "/" in word:
                matches = [path]
            else:
                continue
            for match in matches:
                found |= around(match)
                if len(matches) == 1 and os.path.isdir(match) and os.path.normpath(match) not in bases:
                    bases.append(os.path.normpath(match))
    return found


def around(path: str) -> set:
    """A link lies in one repository and may lead into another."""
    path = os.path.normpath(path)
    found = {repository(os.path.realpath(path))}
    if os.path.islink(path):
        found.add(repository(os.path.realpath(os.path.dirname(path))))
    return found - {""}


def strings(value) -> list:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() if k != "description" for s in strings(v)]
    return [s for v in value for s in strings(v)] if isinstance(value, list) else []


def touched(event: dict) -> tuple:
    """Repositories of a tool call, and a file it writes that is in none."""
    tool, given = str(event.get("tool_name", "")), event.get("tool_input") or {}
    cwd = str(event.get("cwd") or os.getcwd())
    if tool in READ_ONLY:
        return set(), ""
    if tool in FILE_TOOLS and isinstance(given, dict):
        path = os.path.join(cwd, str(given.get("file_path") or given.get("notebook_path") or ""))
        found = around(path)
        temporary = tuple({"/tmp/", os.path.realpath(os.environ.get("TMPDIR") or "/tmp") + "/"})
        return found, "" if found or path.startswith(temporary) else path
    return around(cwd) | named("\n".join(strings(given)), cwd), ""


# --- The session file ---------------------------------------------------------------

def session_path(session: str) -> str:
    return os.path.join(root(), "sessions", hashlib.sha256(session.encode()).hexdigest()[:16] + ".json")


def load(path: str) -> dict:
    try:
        with open(path, "rb") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}
    return {"turns": [], "current": None, "told": [], "paused": [], **data}


def write(path: str, data: dict) -> None:
    data["turns"] = data["turns"][-KEEP_TURNS:]
    new = f"{path}.{os.getpid()}.new"
    with open(new, "w") as handle:
        json.dump(data, handle)
    os.replace(new, path)


@contextlib.contextmanager
def locked(path: str):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path + ".lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def current(data: dict):
    return next((t for t in data["turns"] if t["n"] == data["current"]), None)


def add_turn(data: dict, **more) -> dict:
    data["turns"] = [t for t in data["turns"] if t["folders"] or t["n"] == data["current"]]  # not the empty ones
    data["last"] = max([data.get("last", 0)] + [t["n"] for t in data["turns"]]) + 1
    turn = {"n": data["last"], "time": time.time(), "folders": {}, **more}
    data["turns"].append(turn)
    return turn


# --- Events -------------------------------------------------------------------------

def handle(event: dict) -> str:
    name, session = str(event.get("hook_event_name", "")), str(event["session_id"])
    if name != "PreToolUse" and (event.get("agent_id") or (name not in ENDS and name != "UserPromptSubmit")):
        return ""
    path, key = session_path(session), str(event.get("prompt_id") or event.get("turn_id") or "")
    tops, outside = touched(event) if name == "PreToolUse" else (set(), "")
    if name == "PreToolUse":
        data = load(path)
        turn = current(data)
        if turn and not tops - set(turn["folders"]) and (not outside or "outside" in data["told"]) or not (tops or outside):
            return ""
    with locked(path):
        data = load(path)
        data["session"] = session
        turn = current(data)
        work = []
        if name == "UserPromptSubmit":
            if turn:  # its end was never reported
                work = [("end", top, number, {"late": True}) for top, number in turn["folders"].items()]
            data["current"] = None
            data["current"] = add_turn(data, key=key)["n"]
        elif name == "PreToolUse":
            if tops and not turn:  # work after the end, for example in the background
                turn = add_turn(data, key=key, late=True)
                data["current"] = turn["n"]
            work = [("turn", top, None, {"n": turn["n"]}) for top in sorted(tops - set(turn["folders"]))] if tops else []
        elif turn:
            before = data["turns"][-2] if len(data["turns"]) > 1 else None
            if name == "Stop" and event.get("stop_hook_active") and turn.get("late") and before and before.get("key") == key:
                # A hook had sent the agent straight back to work: that is still the same turn.
                data["turns"].remove(turn)
                for top, number in turn["folders"].items():
                    if before["folders"].get(top):
                        work.append(("end", top, before["folders"][top], {"instead": number}))
                    else:
                        before["folders"][top] = number
                        work.append(("end", top, number, {}))
            else:
                work = [("end", top, number, {}) for top, number in turn["folders"].items()]
            data["current"] = None
        problems = []
        if work:
            undo = heavy()
            for (kind, top, _, _), result in zip(work, undo.save_points(work, session, key, data["paused"])):
                if kind == "turn":
                    turn["folders"][top] = result.get("id")
                if result.get("pause") and top not in data["paused"]:
                    data["paused"].append(top)
                if result.get("problem"):
                    problems.append((f"{top}: {result['problem']}", f"{top} can't be taken back: {result['problem']}"))
        if outside:
            problems.append(("outside", f"{os.path.dirname(outside)} can't be taken back: it is in no Git working folder"))
        fresh = [(tag, text) for tag, text in problems if tag not in data["told"]]
        data["told"] += [tag for tag, _ in fresh]
        write(path, data)
    if work:
        undo.prune_soon()
    return "; ".join(text for _, text in fresh)


def heavy():
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import undo
    return undo


def main() -> int:
    """Never stops a turn: a failure is one message per session, and the exit status is 0."""
    event = None
    try:
        event = json.load(sys.stdin)
        message = handle(event) if isinstance(event, dict) and event.get("session_id") else ""
    except Exception as exc:
        # Nothing could be written down, so say it where it comes once per turn.
        begins = isinstance(event, dict) and event.get("hook_event_name") == "UserPromptSubmit"
        message = f"this turn can't be taken back: {getattr(exc, 'strerror', None) or type(exc).__name__}" if begins else ""
    if message:
        print(json.dumps({"systemMessage": f"agentops undo: {message}."}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
