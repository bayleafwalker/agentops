"""Random histories of three agent sessions and a person in one repository, against `agentops undo`.

usage: undo_histories.py AGENTOPS_CHECKOUT [SECONDS] [SEED] [EDITS]
EDITS is the share of the agents' writes that Edit and Write make, the rest being shell commands.
From a review of the feature; test_undo.py runs a few of them.
Events have the shape real Claude Code 2.1.358 sends: `background_tasks` lists commands and subagents, a
SubagentStop still lists itself, an interrupted subagent sends no SubagentStop, SessionEnd has no list.
WRONG: an undo would take back what another session, or the person outside the turn, wrote.
HELD BACK: a turn is stopped although nobody else wrote anything while it ran, by what the others had going on.
"""
import collections, json, os, random, sys, tempfile, time
from pathlib import Path

ROOT = Path(sys.argv[1]).resolve() / "scripts" if __name__ == "__main__" else Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]
if __name__ == "__main__":
    os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
from test_undo import Folder, hanging_git  # noqa: E402
from turn_undo.touch import only_reads  # noqa: E402

FILES, SLOW = ["plan.py", "notes.txt", "a.txt", "b.txt"], "sleep 25; echo x > notes.txt"
READS = ["git status && cat plan.py", "git log --oneline -5 | head -3", "rg -n 'plan 1' lib", "ls lib 2>/dev/null", "sed -n 1,40p plan.py"]


def history(seed: int, base: Path, sick: bool, edits: float = 0, names=("ann", "ben", "cat")):
    dice, g, count, wrote, turns = random.Random(seed), Folder(base).start(), 0, [], {}
    good = g.env["PATH"]
    hanging_git(g, base, g)
    bad = g.env["PATH"]
    who = {n: dict(k=0, open=False, work=[], stuck=False, gone=False) for n in names}
    denied, last = {}, {}  # path -> who was refused which text; path -> who wrote it last
    marks = []  # (time, session, what it has going on)

    def listed(me):
        return [{"id": i, "type": t, "status": "running", **({"command": SLOW} if t == "shell" else {})} for i, t in me["work"]]

    def write(name, key="", me=None, tool=None):
        nonlocal count
        count += 1
        path, text, luck = dice.choice(FILES), f"{name} {count}\n", random.Random(count)
        if path in denied and denied[path][0] != name and luck.random() < .5:
            text = denied.pop(path)[1]  # makes the very change that another session was refused
        began, refused = time.time(), bool(edits and me and luck.random() < .2)
        if me and (refused or luck.random() < edits):
            file = g.top / path
            there = file.exists() and count % 2
            given = {"old_string": g.read(path), "new_string": text} if there else {"content": text}
            call = dict(tool_name="Edit" if there else "Write", tool_input={"file_path": str(file), **given}, tool_use_id=f"t{count}")
            g.hook("PreToolUse", name, key, **call)
            turns.setdefault((name, me["k"]), [began, None])
            if refused:  # nothing more is reported then
                denied[path] = name, text
                return
            g.write(path, text)
            g.hook("PostToolUse", name, key, **call)
        else:
            if me:
                tool()
            g.write(path, text)
        last[path] = name
        wrote.append((time.time(), name, path))

    for _ in range(dice.randint(10, 26)):
        if dice.random() < .12:
            write("person")
            continue
        name = dice.choice(list(who))
        if who[name]["gone"]:  # after /clear only its background work goes on
            if who[name]["work"]:
                who[name]["work"].pop()
                write(name)
            continue
        me, key = who[name], f"p{who[name]['k']}"
        g.env["PATH"] = bad if sick and dice.random() < .06 else good

        def tool(command="make", name=name, key=key, me=me, **more):
            began = time.time()
            g.hook("PreToolUse", name, key, tool_name="Bash", tool_input={"command": command, **more})
            turns.setdefault((name, me["k"]), [began, None])

        if not me["open"] and me["k"] and dice.random() < .12:
            g.hook("SessionEnd", name, key, reason="clear")
            me["gone"] = True
            who[name + "+"] = dict(k=0, open=False, work=[], stuck=False, gone=False)
        elif not me["open"]:
            if me["work"] and dice.random() < .6:
                task = me["work"][0]
                write(name)
                if task[1] == "subagent":
                    g.hook("SubagentStop", name, key, agent_id=task[0], agent_type="Explore", background_tasks=listed(me))
                    me["work"].pop(0)
                else:  # the agent is told in a message of its own
                    me["work"].pop(0)
                    g.hook("UserPromptSubmit", name, key + "n", tool=0)
                    g.hook("Stop", name, key + "n", background_tasks=listed(me))
            else:
                me["k"] += 1
                me["open"] = True
                g.hook("UserPromptSubmit", name, f"p{me['k']}", tool=0)
        else:
            step = dice.choice(["write"] * 4 + ["read"] * 3 + ["shell", "subagent", "interrupt"] + ["stop"] * 4)
            if step == "write":
                write(name, key, me, tool)
            elif step == "read":
                command = dice.choice(READS)
                g.tool(command, name, key) if only_reads(command) else tool(command)  # reading does not begin a turn's record
            elif step == "shell":
                tool(SLOW, run_in_background=True)
                me["work"].append((f"b{count}{len(me['work'])}", "shell"))
            elif step == "subagent":
                count, began = count + 1, time.time()
                g.hook("SubagentStart", name, key, agent_id=f"h{count}", agent_type="Explore")
                g.hook("PreToolUse", name, key, agent_id=f"h{count}", tool_name="Bash", tool_input={"command": "make"})
                turns.setdefault((name, me["k"]), [began, None])
                me["work"].append((f"h{count}", "subagent"))
            elif step == "interrupt":  # ends the subagents, without a SubagentStop
                me["stuck"] |= any(t == "subagent" for _, t in me["work"])
                me["work"] = [w for w in me["work"] if w[1] == "shell"]
                g.hook("Interrupt", name, key, reason="stop")
                me["open"] = False
            else:
                g.hook("Stop", name, key, background_tasks=listed(me))
                me["open"] = False
            if not me["open"] and (name, me["k"]) in turns:
                turns[name, me["k"]][1] = time.time()
        touched = (name, me["k"]) in turns
        marks.append((time.time(), name, "turn open" if me["open"] and touched else "work running" if me["work"]
                      else "subagent was interrupted" if me["stuck"] else "nothing"))
    g.env["PATH"] = good
    store = next((base / "store").glob("*/saves"), base)
    numbers = {}
    for f in sorted(store.glob("*.json")):
        s = json.loads(f.read_text())
        if s["kind"] == "turn":
            numbers.setdefault((s["session"], int(s["key"].strip("pn"))), s["id"])
    ends, result = {}, []
    for turn, (began, ended) in turns.items():
        if turn not in numbers:
            continue
        done = g.run("turn", str(numbers[turn]), "--dry-run", "--json")
        if not done.stdout:
            continue
        ends[turn[0]] = turn, done.stdout
        plan, ended = json.loads(done.stdout), ended or float("inf")
        stops = {e["path"]: e["reason"] for e in plan["stops"]}
        paths = {e["path"] for k in ("change_back", "bring_back", "remove") for e in plan[k]}
        wrong = [w for w in wrote if w[2] in paths - set(stops) and w[1] != turn[0]
                 and (began < w[0] < ended and w[1] != "person" or w[0] > ended and last.get(w[2]) == w[1]
                      and not (w[1] == "person" and any("also by you" in x for x in plan["notes"])))]  # the preview says so
        others = [w for w in wrote if began < w[0] < ended and w[1] not in (turn[0], "person")]
        held = [r for r in stops.values() if "worked here" in r]
        state = {}
        for when, name, what in marks:
            if name != turn[0] and when <= began:
                state[name] = {what}
            elif name != turn[0] and when < ended:
                state.setdefault(name, set()).add(what)
        going = set().union(*state.values()) if state else set()
        cause = next((c for c in ("turn open", "work running", "subagent was interrupted") if c in going), "nothing")
        result.append((turn, wrong, bool(paths), bool(others), bool(held), cause, held))
    for turn, shown in ends.values():  # each session's last turn is really taken back, if nothing stops it
        plan = json.loads(g.run("turn", str(numbers[turn]), "--dry-run", "--json").stdout or shown)
        if plan["stops"] or not (paths := {e["path"] for k in ("change_back", "bring_back", "remove") for e in plan[k]}):
            continue
        was = {f: g.read(f) for f in FILES if (g.top / f).exists()}
        g.run("turn", str(numbers[turn]), "--confirm", plan["confirm"], "--json")
        now = {f: g.read(f) for f in FILES if (g.top / f).exists()}
        assert {f for f in FILES if was.get(f) != now.get(f)} == paths, (seed, turn, was, now, paths)
        break
    return result


if __name__ == "__main__":
    until, seed = time.time() + float((sys.argv + ["", "60"])[2] or 60), int((sys.argv + ["0"] * 3)[3]) * 1_000_000
    n = plans = wrong = 0
    table, share = collections.Counter(), float((sys.argv + ["0"] * 4)[4])
    while time.time() < until:
        with tempfile.TemporaryDirectory() as base:
            for turn, bad, any_paths, others, held, cause, why in history(seed + n, Path(base).resolve(), n % 3 == 0, share):
                plans += 1
                if bad:
                    wrong += 1
                    print("WRONG seed", seed + n, turn, bad)
                if any_paths and not others and n % 3:
                    table[cause, held] += 1
                    if held and cause == "nothing":
                        print("held, nothing going on: seed", seed + n, turn, why)
        n += 1
    print(f"{n} histories, {plans} plans, {wrong} wrong")
    for cause in ("nothing", "turn open", "work running", "subagent was interrupted"):
        print(f"  nobody else wrote; others had: {cause:25} held back {table[cause, True]} of {table[cause, True] + table[cause, False]}")
