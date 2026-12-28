"""Hook entry of `agentops undo`: save a repository just before a turn first touches it.

It runs before every tool call that can change files, so it stays small: when nothing new
is touched it reads one file and exits, without Git and without the rest of the tool.

A session file holds the turns of one session and, for each, the folders it touched with
the number of their save point: {"turns": [{"n", "time", "key", "folders": {top: id or null}}],
"current": n or null, "told": [...], "paused": [...]}. null means that saving failed.

A call takes at most LIMIT seconds, whatever hangs: a child does the work and is killed when
the time is up. What was not looked at or saved is noted next to the session file, without a
lock, and told with the next prompt and in the preview of an undo.
"""
import contextlib
import fcntl
import glob
import hashlib
import json
import os
import re
import select
import signal
import sys
import time

START = time.monotonic()
LIMIT = float(os.environ.get("AGENTOPS_UNDO_LIMIT") or 2)  # for the whole call; tests on a busy machine set more
HARD, SOFT, SEARCH = LIMIT * .875, LIMIT * .7, LIMIT / 4  # child killed; work stopped; looking for paths stopped
KEEP_TURNS = 50
FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
READ_ONLY = {"Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch", "TodoWrite", "ToolSearch", "AskUserQuestion", "Agent", "Task"}
ENDS = {"Stop", "StopFailure", "Interrupt", "SessionEnd"}
HELPERS = {"SubagentStart", "SubagentStop"}
MAX_TEXT, MAX_MATCHES = 200_000, 2000
QUOTED = re.compile(r'"([^"\n]*)"|\'([^\'\n]*)\'')
WORD = re.compile(r"(?:\\.|[^\s\"'`;|&()<>{}=,\[\]\\])+")
ASSIGNED = re.compile(r"\b([A-Za-z_]\w*)=(\"[^\"]*\"|'[^']*'|[^\s;&|]+)")
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")

# A lone star is mostly a product, a bullet or a patch marker; after these it means every file.
TAKES_ALL = {"rm", "mv", "cp", "chmod", "chown", "sed", "in", "touch"}
# Shell programs that only read, whatever their arguments are, except the listed options.
READERS = {"cat": (), "ls": (), "head": (), "tail": (), "wc": (), "grep": (), "stat": (), "pwd": (), "echo": (), "cd": (),
           "true": (), "rg": ("--pre", "--hostname-bin"), "git": ("--ou", "--ex", "--te")}
GIT_READERS = {"status", "log", "diff", "show", "rev-parse", "ls-files", "blame"}
PIECE = re.compile(r"""([A-Za-z0-9._/:=@,+-]+)|'([^'\x00-\x1f]*)'|( +)|(&&|;|\|)""")
SILENCED = re.compile(r" 2>/dev/null(?=[ ;|]|$)")
RANGE = re.compile(r"\d+(,(\d+|\$))?p")
MAX_EDIT = 2 * 1024 * 1024
EXITS = {"other", "prompt_input_exit"}  # Claude Code ends, and its background work with it, unless the
# user chose "Move to background and exit", which looks the same here. After /clear it goes on.
FINISHED = {"completed", "failed", "killed", "stopped"}


class TooSlow(BaseException):
    pass


@contextlib.contextmanager
def until(moment: float):
    """Raise TooSlow at this moment of the monotonic clock."""
    def stop(*_):
        raise TooSlow

    signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, max(moment - time.monotonic(), 0.001))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def only_reads(command: str) -> bool:
    """Whether a shell command is one line of known readers, joined by && ; or |. Everything else may write.

    Words are plain characters and 'single quotes', in which the shell reads nothing special.
    """
    parts: list = [[]]
    word, at, command = None, 0, SILENCED.sub("", command)
    while at < len(command):
        piece = PIECE.match(command, at)
        if not piece:
            return False
        at = piece.end()
        plain, quoted, space, join = piece.groups()
        if space or join:
            word = None
            if join:
                parts.append([])
        elif word is None:
            word = plain if quoted is None else quoted
            parts[-1].append(word)
        else:
            parts[-1][-1] += plain if quoted is None else quoted
    for program, *given in (part or [""] for part in parts):
        if program == "sed":
            if len(given) < 2 or given[0] != "-n" or not RANGE.fullmatch(given[1]) or any(w.startswith("-") for w in given[2:]):
                return False
            continue
        if program not in READERS or READERS[program] and any(w.startswith(READERS[program]) for w in given):
            return False
        if program == "git":
            while given[:1] == ["-C"] or given[:1] == ["--no-pager"]:
                given = given[2 if given[0] == "-C" else 1:]
            if not given or given[0] not in GIT_READERS:
                return False
    return True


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


def named(text: str, cwd: str, found: set) -> bool:
    """Repositories around the paths that a command names.

    Folders named earlier count as starting points for later relative paths, because of
    `cd` and `git -C`. Variables are replaced when the command or the environment sets them.
    Adds to `found` as it goes, so that a search that is cut off is not lost. False: not all was looked at.
    """
    complete, text = len(text) <= MAX_TEXT, text[:MAX_TEXT]
    values = dict(os.environ)
    values.update((name, value.strip("\"'")) for name, value in ASSIGNED.findall(text))
    for _ in range(3):
        text = VARIABLE.sub(lambda m: values.get(m[1] or m[2], m[0])[:512], text)
        complete, text = complete and len(text) <= MAX_TEXT, text[:MAX_TEXT]
    words = [a or b for a, b in QUOTED.findall(text)] + [re.sub(r"\\(.)", r"\1", w) for w in WORD.findall(text)]
    words += [part for w in words if ":" in w for part in w.split(":")]
    bases, seen = [cwd], {"*", "**", "***"}
    for part in re.split(r"[;|&\n]", text):
        before, star, _ = part.partition(" *")
        if star and TAKES_ALL & set(before.split()) and "*" in part.split():
            seen.discard("*")
    for word in words:
        word = os.path.expanduser(word) if word.startswith("~") else word
        if not word or word in seen or len(word) > 4096 or "\0" in word:
            continue
        seen.add(word)
        for base in ([""] if word.startswith("/") else bases[-10:]):
            path = os.path.join(base, word)
            if any(c in word for c in "*?") and not os.path.lexists(path):
                matches, folders = [], set()
                with contextlib.suppress(re.error, OSError):
                    for match in glob.iglob(path):
                        folder = os.path.dirname(match)
                        if folder in folders and not os.path.isdir(match) and not os.path.islink(match):
                            continue  # in the same repository as the one before
                        folders.add(folder)
                        if len(matches) >= MAX_MATCHES:
                            complete = False
                            break
                        matches.append(match)
            elif os.path.lexists(path) or "/" in word:
                matches = [path]
            else:
                continue
            for match in matches:
                found |= around(match)
                if len(matches) == 1 and os.path.isdir(match) and os.path.normpath(match) not in bases:
                    bases.append(os.path.normpath(match))
    return complete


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
    """Repositories a tool call can change, a file it writes that is in none, and whether all was looked at."""
    tool, given = str(event.get("tool_name", "")), event.get("tool_input") or {}
    cwd = str(event.get("cwd") or os.getcwd())
    found: set = set()
    try:
        with until(min(time.monotonic() + SEARCH, START + SOFT)):
            if tool in READ_ONLY or tool == "Bash" and isinstance(given, dict) and only_reads(str(given.get("command", ""))):
                return set(), "", True
            if tool in FILE_TOOLS and isinstance(given, dict):
                path = os.path.join(cwd, str(given.get("file_path") or given.get("notebook_path") or ""))
                found |= around(path)
                temporary = tuple({"/tmp/", os.path.realpath(os.environ.get("TMPDIR") or "/tmp") + "/"})
                return found, "" if found or path.startswith(temporary) else path, True
            found |= around(cwd)
            return found, "", named("\n".join(strings(given)), cwd, found)
    except TooSlow:
        return found, "", False


# --- The session file ---------------------------------------------------------------

def session_path(session: str) -> str:
    return os.path.join(root(), "sessions", hashlib.sha256(session.encode()).hexdigest()[:16] + ".json")


def load(path: str) -> dict:
    try:
        with open(path, "rb") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}
    data = {"turns": [], "current": None, "told": [], "paused": [], "slow": {}, "tasks": False, "helpers": [], "busy": [], **data}
    data["taken"] = []
    for name in sorted(glob.glob(glob.escape(path) + ".missed.*")):
        if name.endswith(".new"):
            continue
        with contextlib.suppress(OSError, ValueError):
            with open(name) as handle:
                missed = json.load(handle)
            if "helper" in missed:
                helper(data, *missed["helper"])
                data["taken"].append(name)
                continue
            turn = next((t for t in data["turns"] if t["n"] == missed["n"]), None) or next(iter(data["turns"][-1:]), None)
            if turn is None:
                continue  # nothing to attach it to yet
            data["taken"].append(name)
            for top in missed.get("folders", []):
                if top not in turn["folders"]:
                    turn["folders"][top] = None
                    turn.setdefault("late_folders", []).append(top)
            turn.setdefault("late_ends", []).extend(missed.get("ends", []))
            turn["unchecked"] = turn.get("unchecked", 0) + missed.get("unchecked", 0)
    return data


def helper(data: dict, name: str, agent: str) -> None:
    """A subagent began or ended."""
    data["helpers"] = [a for a in data["helpers"] if a != agent] + ([agent] if name != "SubagentStop" else [])


def watch(data: dict, event: dict) -> bool:
    """Take in what an event says about work beside the turn, and tell whether any may still be running."""
    name, given, listed = event.get("hook_event_name"), event.get("tool_input"), event.get("background_tasks")
    if isinstance(listed, list) or name == "SessionEnd" and event.get("reason") in EXITS:
        going = [t if isinstance(t, dict) else {} for t in listed or []]
        going = [t for t in going if t.get("status") not in FINISHED and not only_reads(str(t.get("command", "")))]
        data["tasks"] = any(t.get("type") != "subagent" for t in going)
        if name != "SubagentStop":  # an interrupted subagent sends no stop of its own
            data["helpers"] = [str(t.get("id")) for t in going if t.get("type") == "subagent"]
    elif name == "PreToolUse" and (event.get("tool_name") == "Monitor" or isinstance(given, dict) and given.get("run_in_background")
                                   and event.get("tool_name") != "Agent"):
        data["tasks"] = True  # until a list says otherwise
    if event.get("agent_id") and (name in HELPERS or name == "PreToolUse"):
        helper(data, name, str(event["agent_id"]))
    return bool(data["tasks"] or data["helpers"])


# --- What an edit makes of a file ---------------------------------------------------

def blob(data) -> str:
    """Git's name for this content; empty for no file."""
    return "" if data is None else hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def results(tool: str, given: dict, data) -> list:
    """What a file may hold after a call of Edit, MultiEdit or Write. A wrong guess only means that nothing is proven."""
    if tool == "Write":
        text = str(given.get("content", ""))
        return [text.encode()] + ([text.replace("\n", "\r\n").encode()] if data and b"\r\n" in data else [])
    windows, found = bool(data) and b"\r\n" in data, {(data or b"").decode().replace("\r\n", "\n")}
    for edit in given.get("edits") or [given]:
        old, new = str(edit.get("old_string", "")), str(edit.get("new_string", ""))
        times = -1 if edit.get("replace_all") else 1
        if not old:
            found = {new for text in found if not text}
            continue
        # Claude Code takes the line end along when it removes text.
        found = {text.replace(o, new, times) for text in found for o in ([old] if new else [old, old + "\n"]) if o in text}
    return [(text.replace("\n", "\r\n") if windows else text).encode() for text in found]


def edit_of(event: dict):
    """The content before a file tool's call and what it will be after it."""
    tool, given = str(event.get("tool_name", "")), event.get("tool_input")
    if event.get("hook_event_name") != "PreToolUse" or tool not in FILE_TOOLS or tool == "NotebookEdit" or not isinstance(given, dict):
        return None
    path = os.path.realpath(os.path.join(str(event.get("cwd") or os.getcwd()), str(given.get("file_path") or "")))
    top = repository(path)
    try:
        data = None
        if os.path.lexists(path):
            if os.path.getsize(path) > MAX_EDIT or not os.path.isfile(path):
                return None
            with open(path, "rb") as handle:
                data = handle.read()
        after = [blob(result) for result in results(tool, given, data)]
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    known = top and event.get("tool_use_id")
    return {"id": known, "top": top, "path": os.path.relpath(path, top), "before": blob(data), "after": after} if known else None


def note_edit(session: str, line: dict) -> None:
    """Without a lock. A missing line leaves a gap, so that nothing is proven."""
    with contextlib.suppress(OSError), open(session_path(session) + ".edits", "a") as handle:
        handle.write(json.dumps(line) + "\n")


def edits(session: str, top: str, number: int) -> dict:
    """The session's own edits in the turn that began with this save point: path -> [(when done, before, possible results)].

    Only those that the tool reported as done: a call that is refused or fails has the same event before it.
    """
    turns = [n for t in load(session_path(session))["turns"] if t["folders"].get(top) == number for n in (t["n"], *t.get("also", []))]
    begun, found = {}, {}
    with contextlib.suppress(OSError), open(session_path(session) + ".edits") as handle:
        for line in handle:
            with contextlib.suppress(ValueError, KeyError):
                entry = json.loads(line)
                if "done" not in entry:
                    begun[entry["id"]] = entry
                    continue
                edit = begun.pop(entry["done"])
                if edit["n"] in turns and edit["top"] == top:
                    found.setdefault(edit["path"], []).append((entry["time"], edit["before"], edit["after"]))
    return found


def put(name: str, data: dict) -> None:
    """A small file of its own: needs no lock."""
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(name), mode=0o700, exist_ok=True)
        with open(name + ".new", "w") as handle:
            json.dump(data, handle)
        os.replace(name + ".new", name)


def miss(session: str, number, **what) -> None:
    """Note a call that could not be handled in time: `folders`, `ends` or `unchecked`."""
    put(f"{session_path(session)}.missed.{time.time_ns()}.{os.getpid()}", {"n": number, **what})


def mark(top: str, session: str, kind: str = "blind") -> None:
    """Note work without a save point in the repository's store, so that no other turn claims it."""
    put(os.path.join(root(), hashlib.sha256(os.fsencode(os.path.realpath(top))).hexdigest()[:16], "missed",
                     f"{time.time_ns()}.{os.getpid()}.json"), {"time": time.time(), "session": session, "kind": kind})


def write(path: str, data: dict) -> None:
    data["turns"] = data["turns"][-KEEP_TURNS:]
    taken = data.pop("taken", [])
    new = f"{path}.{os.getpid()}.new"
    with open(new, "w") as handle:
        json.dump(data, handle)
    os.replace(new, path)
    for name in taken:
        with contextlib.suppress(OSError):
            os.unlink(name)


@contextlib.contextmanager
def locked(path: str):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path + ".lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def current(data: dict):
    return next((t for t in data["turns"] if t["n"] == data["current"]), None)


def add_turn(data: dict, **more) -> dict:
    data["turns"] = [t for t in data["turns"] if t["folders"] or t.get("unchecked") or t["n"] == data["current"]]  # not the empty ones
    data["last"] = max([data.get("last", 0)] + [t["n"] for t in data["turns"]]) + 1
    turn = {"n": data["last"], "time": time.time(), "folders": {}, **more}
    data["turns"].append(turn)
    return turn


# --- Events -------------------------------------------------------------------------

def handle(event: dict, tell) -> str:
    """Do what an event asks for. `tell` passes on what is known about the call, in case it is cut off."""
    name, session = str(event.get("hook_event_name", "")), str(event["session_id"])
    if name == "PostToolUse":  # sent only when the call succeeded
        if event.get("tool_name") in FILE_TOOLS and event.get("tool_use_id"):
            note_edit(session, {"done": event["tool_use_id"], "time": time.time()})
        return ""
    if name not in HELPERS and name != "PreToolUse" and (event.get("agent_id") or name not in {"UserPromptSubmit", *ENDS}):
        return ""
    path, key = session_path(session), str(event.get("prompt_id") or event.get("turn_id") or "")
    tops, outside, complete = touched(event) if name == "PreToolUse" else (set(), "", True)
    data, edit = load(path), edit_of(event)
    turn = current(data)
    if name == "PreToolUse":
        was = data["tasks"], list(data["helpers"])
        watch(data, event)
        news = bool(tops) and was[0] != data["tasks"] or set(was[1]) != set(data["helpers"])
        if not complete:
            miss(session, turn and turn["n"], unchecked=1)
        if not news and (turn and not tops - set(turn["folders"]) and (not outside or "outside" in data["told"])
                         or not (tops or outside)):
            if turn and edit:
                note_edit(session, {"n": turn["n"], **edit})
            return ""
        tell({"number": turn and turn["n"], "folders": sorted(tops - set(turn["folders"] if turn else ()))})
    elif turn and name not in HELPERS:
        tell({"number": turn["n"], "ends": [top for top, number in turn["folders"].items() if number]})
    with until(START + SOFT), locked(path):
        data = load(path)
        data["session"] = session
        turn = current(data)
        work, unsaved, running = [], "", watch(data, event)
        if name == "UserPromptSubmit":
            if turn:  # its end was never reported
                work = [("end", top, number, {"late": True}) for top, number in turn["folders"].items()]
            for old in data["turns"]:
                if old is not turn:
                    work += [("end", top, old["folders"].get(top), {"late": True}) for top in old.pop("again", [])]
                if shortfall(old) and not old.get("said"):
                    old["said"], unsaved = True, f"an earlier turn was not saved in time: {shortfall(old)}"
            data["current"] = None
            data["current"] = add_turn(data, key=key)["n"]
        elif name == "PreToolUse":
            if tops and not turn:  # work after the end, for example in the background
                turn = add_turn(data, key=key, late=True)
                data["current"] = turn["n"]
            work = [("turn", top, None, {"n": turn["n"]}) for top in sorted(tops - set(turn["folders"]))] if tops else []
        elif turn and name in ENDS:
            before = data["turns"][-2] if len(data["turns"]) > 1 else None
            if name == "Stop" and event.get("stop_hook_active") and turn.get("late") and before and before.get("key") == key:
                # A hook had sent the agent straight back to work: that is still the same turn.
                data["turns"].remove(turn)
                before["also"] = [*before.get("also", []), turn["n"], *turn.get("also", [])]
                for top, number in turn["folders"].items():
                    if before["folders"].get(top):
                        work.append(("end", top, before["folders"][top], {"instead": number}))
                    else:
                        before["folders"][top] = number
                        work.append(("end", top, number, {}))
                turn = before
            else:
                work = [("end", top, number, {}) for top, number in turn["folders"].items()]
            data["current"] = None
        if name == "SessionEnd":  # nobody will try again to save an end that failed
            data["busy"] = sorted({*data["busy"], *(top for old in data["turns"] for top in old.pop("again", []))})
        if name != "PreToolUse":
            ended, now = {top for _, top, *_ in work}, current(data)
            work = [(kind, top, number, {**more, "busy": True} if running else more) for kind, top, number, more in work]
            if running:  # what runs on may still change files
                data["busy"] = sorted({*data["busy"], *ended})
            else:
                work += [("idle", top, None, {}) for top in data["busy"] if top not in ended and not (now and top in now["folders"])]
                data["busy"] = [top for top in data["busy"] if top not in ended]
        problems = []
        signal.setitimer(signal.ITIMER_REAL, 0)  # from here on the jobs watch the time, so that this is written down
        if work:
            undo = heavy()
            for (kind, top, number, more), result in zip(work, undo.save_points(work, session, key, data["paused"], START + SOFT)):
                if kind == "turn":
                    turn["folders"][top] = result.get("id")
                if kind == "idle":
                    if not result or "id" in result:
                        data["busy"].remove(top)
                elif result.get("late"):
                    whose = turn if kind == "turn" else next(t for t in data["turns"] if t["folders"].get(top) == number)
                    whose.setdefault("late_folders" if kind == "turn" else "late_ends", []).append(top)
                    if kind == "end" and not more.get("late"):
                        whose.setdefault("again", []).append(top)
                    data["slow"][top] = data["slow"].get(top, 0) + (result["late"] == "slow")
                    if data["slow"][top] > 1 and top not in data["paused"]:
                        data["paused"].append(top)
                        problems.append((f"{top}: slow", f"{top} was too slow to save twice, so it is no longer saved in this session"))
                elif result.get("problem"):
                    problems.append((f"{top}: {result['problem']}", f"{top} can't be taken back: {result['problem']}"))
        if outside:
            problems.append(("outside", f"{os.path.dirname(outside)} can't be taken back: it is in no Git working folder"))
        fresh = [(tag, text) for tag, text in problems if tag not in data["told"]]
        data["told"] += [tag for tag, _ in fresh]
        write(path, data)
    if turn and edit:
        note_edit(session, {"n": turn["n"], **edit})
    if work:
        undo.prune_soon()
    return "; ".join(([unsaved] if unsaved else []) + [text for _, text in fresh])


def shortfall(turn: dict) -> str:
    """What a turn did that could not be recorded in time."""
    parts = []
    for where, text in (("late_folders", "can't be taken back there"), ("late_ends", "the end was saved later or not at all")):
        tops = sorted(set(turn.get(where, [])))
        if tops:
            parts.append(", ".join(tops[:3]) + (f" and {len(tops) - 3} more" if len(tops) > 3 else "") + f": {text}")
    if turn.get("unchecked"):
        parts.append(f"{turn['unchecked']} command(s) could not be looked through, so repositories may be missing")
    return "; ".join(parts)


def heavy():
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import undo
    return undo


def work_on(event: dict, pipe: int) -> None:
    """The child: sends lines of JSON, what it knows first and its message last."""
    def tell(facts) -> None:
        os.write(pipe, json.dumps(facts).encode() + b"\n")

    message = ""
    try:
        message = handle(event, tell)
    except TooSlow:
        return  # as if it had been killed: the parent makes a note of it
    except Exception as exc:
        # Nothing could be written down, so say it where it comes once per turn.
        if event.get("hook_event_name") != "UserPromptSubmit":
            return
        message = f"this turn can't be taken back: {getattr(exc, 'strerror', None) or type(exc).__name__}"
    tell({"message": message})


def main() -> int:
    """Never stops a turn: the exit status is 0, and the call is over within LIMIT."""
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(event, dict) or not event.get("session_id"):
        return 0
    readable, writable = os.pipe()
    child = os.fork()
    if not child:
        try:
            os.setpgid(0, 0)
            os.close(readable)
            nothing = os.open(os.devnull, os.O_RDWR)
            for number in (0, 1, 2):  # whoever waits for the output must not wait for this process
                os.dup2(nothing, number)
            work_on(event, writable)
        finally:
            os._exit(0)
    os.close(writable)
    raw, over = b"", False
    while not over and not (raw.endswith(b"\n") and b'\n{"message"' in b"\n" + raw) and (left := START + HARD - time.monotonic()) > 0:
        if select.select([readable], [], [], left)[0]:
            piece = os.read(readable, 65536)
            raw, over = raw + piece, not piece
    for stop, number in ((os.kill, child), (os.killpg, child)):  # what hangs goes with it
        with contextlib.suppress(OSError):
            stop(number, signal.SIGKILL)
    facts = [json.loads(line) for line in raw.split(b"\n")[:-1]]
    name, session = event.get("hook_event_name"), str(event["session_id"])
    message = facts[-1].get("message") if facts else None
    if message is None and name in HELPERS:
        miss(session, None, helper=[name, str(event.get("agent_id"))])
    if message is None and name in {"PreToolUse", "UserPromptSubmit", *ENDS} and not (event.get("agent_id") and name != "PreToolUse"):
        known = facts[0] if facts else {"number": None, "unchecked": 1} if name == "PreToolUse" else {}
        if known:
            miss(session, **known)
        for top in known.get("folders", []):
            mark(top, session)
        if name == "UserPromptSubmit":
            message = "this hook took too long, so the last turn and this one may not be saved completely"
    if message:
        print(json.dumps({"systemMessage": f"agentops undo: {message}."}))
    return 0
