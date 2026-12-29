#!/usr/bin/env python3
"""The list of steps only you can do: act, skip, ask, or say it is done.

  agentops todo                     open the list (plain text when not on a terminal)
  agentops todo --json              the same list for programs
  agentops todo status              one row for a prompt, from the copy on this machine
  agentops todo show KEY            one entry, open or closed, and how it ended
  agentops todo show KEY --command 2   only the second command, to copy or pipe

For agents:
  agentops todo view [NAME]         what the user sees: the list or one entry, with its keys
  agentops todo results             what became of the entries: done, decided, put off, failed (--since 3d, --mine)
  agentops todo log [KEY]           the durable record: what was run or decided, by whom, checked or not (--since 30d)
  agentops todo practice [FILE]     try the real pages on a throwaway list
  agentops todo add --example       print an entry to fill in (or: --example session, decide, action)
  agentops todo add FILE            add or update an entry by its key (- reads stdin)
  agentops todo withdraw KEY --reason TEXT
  agentops todo adopt req_... FILE  put an entry on the list that stands for the request of another tool
  agentops todo take KEY TEXT       take what the user left to you, with what you do about it
  agentops todo questions           open questions from the user
  agentops todo pick KEY            take a question before you answer it; again within 10 minutes: still at it
  agentops todo answer KEY TEXT
  agentops todo check-actions FILE  check a reviewed action file

Without anyone:
  agentops todo sweep               take off what is settled, mark what may be outdated (--dry-run only tells)
  agentops todo timer install       do that every hour; way back: timer remove
  agentops todo listen              see to it that questions get an answer (listen install; way back: listen remove)

Guide: docs/runbooks/todo.md
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from operator_todo import actions, entry as entries, faults, lane, ledger, origin, practice, screen, settled, text  # noqa: E402
from operator_todo.actions import ActionError, Config, Library  # noqa: E402
from operator_todo.entry import EntryError  # noqa: E402
from operator_todo.store import Owner, Store, StoreError, Unreachable  # noqa: E402


def _check_content(value: Any) -> None:
    """Refuse what looks like a secret. Loaded only when used: it takes longer than the first page may."""
    from operator_requests import _check_content as check
    check(value)


def _refused(exc: BaseException) -> bool:
    module = sys.modules.get("operator_requests")
    return bool(module and isinstance(exc, module.RequestClientError))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentops todo", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--plain", action="store_true", help="print the list and stop")
    parser.add_argument("--others", action="store_true", help="also name open requests from other tools")
    parser.add_argument("--settled", action="store_true", help="what left the list without you in the last 7 days")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    show = commands.add_parser("show", help="one entry and how it ended")
    show.add_argument("key", help="its name, or the number of a request of another tool, req_...")
    show.add_argument("--command", type=int, dest="number", metavar="N", help="print only the Nth command, unreviewed")
    show.add_argument("--commands", action="store_true", help="print only the commands, one per line, unreviewed")
    add = commands.add_parser("add", help="add or update an entry by its key")
    add.add_argument("file", nargs="?", help="JSON file with one entry, or - for stdin")
    add.add_argument("--example", nargs="?", const="steps", choices=("steps", "session", "decide", "action"),
                     help="print an entry to fill in and stop: steps by hand, something to sit down for, a decision, or a "
                          "reviewed action")
    add.add_argument("--again", default="", metavar="REASON", help="why a closed entry is needed again")
    add.add_argument("--dry-run", action="store_true", help="check everything, record nothing")
    withdraw = commands.add_parser("withdraw", help="take back an entry that is no longer needed")
    withdraw.add_argument("key", help="its name, or the number of a request of another tool, req_...")
    withdraw.add_argument("--reason", required=True)
    view = commands.add_parser("view", help="what the user sees: the list, or one entry with its keys")
    view.add_argument("key", nargs="?")
    view.add_argument("--width", type=int, default=80, metavar="N", help="columns of the window (30 to 400, default 80)")
    told = commands.add_parser("results", help="what became of the entries")
    told.add_argument("--since", default="7d", metavar="TIME", help="3d, 12h, 2026-05-01 or a full time (default 7d)")
    told.add_argument("--mine", action="store_true", help="only entries that this session added or changed")
    log = commands.add_parser("log", help="the durable record of what came of the entries")
    log.add_argument("key", nargs="?")
    log.add_argument("--since", default="30d", metavar="TIME", help="3d, 12h, 2026-05-01 or a full time (default 30d)")
    log.add_argument("--mine", action="store_true", help="only entries that this session added")
    log.add_argument("--record", action="store_true", help="only bring the record up to date")
    trial = commands.add_parser("practice", help="the real pages on a throwaway list")
    trial.add_argument("file", nargs="?", help="JSON file with one entry, or - for stdin; without it two invented ones")
    commands.add_parser("questions", help="open questions from the user")
    answer = commands.add_parser("answer", help="answer the open question of an entry")
    answer.add_argument("key")
    answer.add_argument("text")
    pick = commands.add_parser("pick", help="take the open question of an entry; exit code 4: somebody else has it")
    pick.add_argument("key")
    ear = commands.add_parser("listen", help="have questions answered by the session that raised the entry, or by a small fresh one")
    ear.add_argument("what", nargs="?", choices=("install", "remove", "status"), help="the timer that does it all day")
    ear.add_argument("--for", type=float, default=0, dest="minutes", metavar="MINUTES", help="keep looking for so long (default: one look)")
    take = commands.add_parser("take", help="take an entry that the user left to you")
    take.add_argument("key")
    take.add_argument("text", help="what you do about it")
    check = commands.add_parser("check-actions", help="check a reviewed action file")
    check.add_argument("file")
    look = commands.add_parser("sweep", help="look which entries are settled or may be outdated")
    look.add_argument("--dry-run", action="store_true", help="only tell, record nothing")
    clock = commands.add_parser("timer", help="the hourly sweep: install, remove or show it")
    clock.add_argument("what", choices=("install", "remove", "status"))
    stand = commands.add_parser("adopt", help="put an entry on the list that stands for the request of another tool")
    stand.add_argument("request", help="the number of that request, req_...")
    stand.add_argument("file", help="JSON file with the entry, or - for stdin")
    stand.add_argument("--again", default="", metavar="REASON", help="why a closed entry is needed again")
    stand.add_argument("--dry-run", action="store_true", help="check everything, record nothing")
    state = commands.add_parser("status", help="one row from the copy on this machine, without the server")
    for sub in (look, told, log, show, add, withdraw, answer, commands.choices["questions"], view, stand, state):
        sub.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print JSON")
    return parser


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2))


def show_list(store: Store, args: argparse.Namespace) -> int:
    width = max(min(shutil.get_terminal_size((80, 24)).columns, 100), 30)
    try:
        loaded = store.load()
    except Unreachable as exc:
        return _show_copy(store, exc, args.json, width)
    found, others, unreadable = loaded
    left, found = [e for e in found if e.delegated], loaded.waiting
    store.save_copy(found)
    if args.json:
        _print_json({"schema": "agentops-todo-list/v1", "source": "server", "at": text.stamp(text.now()),
                     "entries": [entries.as_json(e) for e in found],
                     "left_to_authors": [entries.as_json(e) for e in left], "other_requests": len(others),
                     "unreadable": [text.clean(s.get("request_id")) for s in unreadable]})
        return 0
    print("\n".join(screen.list_lines(found, width)).rstrip())
    if unreadable:
        print("\n" + "\n".join(screen.unreadable_rows(unreadable, len(unreadable), width)))
    if args.others:
        print("\nOpen requests from other tools:")
        print("\n".join(f"{screen.outside_words(o, width)}\n|   {text.clean(o['request_id'])}" for o in others) or "  none")
    elif others:
        print(f"\n{len(others)} requests from other tools: agentops todo --others")
    _tell_kept(store)
    return 0


def _show_copy(store: Store, why: Exception, as_json: bool, width: int) -> int:
    """An unreachable server is never shown as an empty list."""
    copy = store.read_copy()
    if as_json:
        _print_json({"schema": "agentops-todo-list/v1", "source": "copy" if copy else "none", "error": str(why),
                     "at": copy["at"] if copy else None, "entries": copy["entries"] if copy else None})
        return 3
    print(f"The server cannot be reached ({why}).", file=sys.stderr)
    if copy is None:
        print("There is no earlier copy here, so what waits for you is unknown. Try again later.", file=sys.stderr)
        return 3
    print(f"This is the copy from {text.ago(text.parse_time(copy['at']))}. It may be wrong by now, "
          "and you can only read it.\n")
    for row in copy["entries"]:
        print(f"| {text.clip(text.clean(row.get('title')), width - 2)}")
        print(f"|   Waiting: {text.clip(text.clean(row.get('waiting')), width - 13)}")
        print(f"|   Name: {text.clip(text.clean(row.get('key')), width - 10)}")
    if not copy["entries"]:
        print("Nothing waited for you then.")
    _tell_kept(store)
    return 3


def _tell_kept(store: Store) -> None:
    kept = [row for row in store.outbox.read() if not row["trouble"]]
    if kept:
        print(f"\n{len(kept)} acts of the user are kept here and sent when the server answers: "
              + ", ".join(f"{row['key']} ({text.clean(row['words'])})" for row in kept))


def interactive(store: Store, library: Library) -> int:
    marker = screen.agent_session()
    if marker:
        print(f"Agents can read this list but not act on it (this session has {marker}).\n"
              "  agentops todo view [NAME]       what the user sees\n"
              "  agentops todo results --mine    what became of your entries\n"
              "  agentops todo practice [FILE]   try the keys on a throwaway list\n"
              "If you are the user, open a normal terminal, one that no agent started, and run it there.", file=sys.stderr)
        return 2
    app = screen.App(store, library)
    try:
        return app.run()
    except Unreachable as exc:
        return _show_copy(store, exc, False, app.term.width)


def show_one(store: Store, key: str, as_json: bool, number: int | None = None,
             all_commands: bool = False) -> int:
    history = store.generations(key)
    if not history:
        raise _no_entry(store, key)
    entry, end = entries.from_snapshot(history[-1]), store.ending(history[-1])
    if entry is None:
        raise StoreError("changed", "the stored entry cannot be read")
    entry = store.reload(entry)
    if number is not None:
        commands = [command for _, command in entry.commands]
        if not 1 <= number <= len(commands):
            raise StoreError("not-found", f"this entry has {len(commands)} commands")
        odd = text.odd_characters(commands[number - 1])
        if odd:
            raise StoreError("odd", f"not printed, the command has {', '.join(odd)}; look at it with: todo show {key}")
        print("todo: NOT REVIEWED, an agent wrote this command", file=sys.stderr)
        print(commands[number - 1])
        return 0
    if all_commands:
        print("todo: NOT REVIEWED, an agent wrote these commands", file=sys.stderr)
        code = 0
        for count, (_, command) in enumerate(entry.commands, 1):
            odd = text.odd_characters(command)
            if odd:
                print(f"todo: command {count} is left out, it has {', '.join(odd)}", file=sys.stderr)
                code = 2
            else:
                print(command)
        return code
    if as_json:
        _print_json({**entries.as_json(entry), "ending": end})
        return 0
    print("\n".join(screen.entry_head(entry, 80) + screen.entry_lines(entry, 80)))
    print(f"\nState: {end['state']}")
    if end["note"]:
        print("\n".join(text.quote(end["note"], 80)))
        print(f"Recorded by {origin.words(end['by'])}")
    return 0


def _read(file: str | None) -> entries.Entry:
    if not file:
        raise EntryError(["name the JSON file, or - for stdin"])
    try:
        raw = sys.stdin.read(200_000) if file == "-" else Path(file).read_text(encoding="utf-8")
        doc = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise EntryError([f"cannot read the entry: {exc}"]) from None
    entry = entries.from_input(doc)
    problems = entries.step_problems(entry) + faults.refused(entry)
    if problems:
        raise EntryError(problems)
    return entry


def results(store: Store, args: argparse.Namespace) -> int:
    start = lane.since(args.since)
    if start is None:
        raise EntryError(["--since needs 3d, 12h, 2w, a day such as 2026-05-01, or a full time"])
    if args.mine and store.session == "terminal":
        raise EntryError(["--mine needs a session, and this terminal has none; leave it out"])
    rows = lane.results(store, start, store.session if args.mine else "")
    if getattr(args, "json", False):
        _print_json({"schema": "agentops-todo-results/v1", "since": text.stamp(start), "results": rows,
                     "could_have_decided": lane.needless(rows)})
    else:
        print("\n".join(lane.result_lines(rows, 100)))
    return 0


def log(store: Store, config: Config, args: argparse.Namespace) -> int:
    """Read the record, after making up for what is missing in it. That it cannot be made up for now is only a remark."""
    start = lane.since(args.since)
    if start is None:
        raise EntryError(["--since needs 3d, 12h, 2w, a day such as 2026-05-01, or a full time"])
    if args.mine and store.session == "terminal":
        raise EntryError(["--mine needs a session, and this terminal has none; leave it out"])
    late = ""
    try:
        added = ledger.record(store, config)
        if args.record:
            print(f"{added} added")
            return 0
    except (ledger.LedgerError, StoreError, OSError) as exc:
        if args.record:
            raise
        late = f"the newest may be missing: {exc}"
    rows = [r for r in ledger.events(config) if text.parse_time(r["at"]) >= start and (not args.key or r["entry"] == args.key)
            and (not args.mine or r["raised_by"]["session"] == store.session[:64])]
    if late:
        print(f"todo: {late}", file=sys.stderr)
    if getattr(args, "json", False):
        _print_json({"schema": "agentops-todo-log/v1", "since": text.stamp(start), "may_be_incomplete": late or None, "events": rows})
    else:
        print("\n".join(ledger.told(rows, 100)) or "Nothing is recorded for that.")
    return 0


def add(store: Store, library: Library, args: argparse.Namespace) -> int:
    entry = _read(args.file)
    _check_content([entries.to_packet(entry), entry.action["params"] if entry.action else {}])
    if not entry.items:
        if library.config.default_item is None:
            raise EntryError(["`items` is missing: name the tracker item that waits "
                              f"(or set default_item in {Config.path()})"])
        entry.items = [library.config.default_item]
    request = getattr(args, "request", "")
    if request:
        store.foreign(request)
    note = "its steps are shown to the user as not reviewed" if entry.steps and entry.kind != "decide" else ""
    note = "\nnote: ".join(filter(None, [note, *entries.step_hints(entry), *faults.hints(entry)]))
    if entry.action:
        ready = library.prepare(entry.action, fresh=True)
        outcome = actions.check(ready)
        if outcome.state == "done":
            raise EntryError([f"this is already done, so there is nothing to add: {outcome.detail or 'the check passes'}"])
        if outcome.state == "unknown":
            note = f"the check gave no clear answer here: {outcome.detail}"
    notes = [note] if note else []
    if entry.done_when and "cannot_check" not in entry.done_when[0] and not entry.action:
        answer = settled.ask(entry, settled.Sources(library))
        if answer.state == "settled":
            raise EntryError([f"this is already settled, so there is nothing to add: {answer.words}"])
        if answer.state != "open":
            notes.append(f"`done_when` cannot be answered now: {answer.words}")
    what = "it may not open" if entry.kind == "session" else "the steps may not work"
    notes += [f"{what} here: {row}" for row in settled.dry_check(entry)]
    note = "; ".join(notes)
    again = text.clean(args.again).strip()[:300]
    result = "valid" if args.dry_run else store.adopt(request, entry, again) if request else store.put(entry, again)
    if getattr(args, "json", False):
        _print_json({"key": entry.key, "result": result, "note": note or None})
    else:
        print(f"{result}: {entry.title} (its name for the user is {entry.key}; its number changes)" + (f"\nnote: {note}" if note else ""))
    return 0


def show_foreign(store: Store, request_id: str, as_json: bool) -> int:
    """The request of another tool, as its author wrote it."""
    other = store.foreign(request_id)
    packet = other["packet"] if isinstance(other.get("packet"), dict) else {}
    rows = {"title": packet.get("required_outcome"), "why": packet.get("reason"), "waits_for": (packet.get("blocker") or {}).get("condition"),
            "steps": [s.get("instruction") for s in (packet.get("procedure") or {}).get("steps") or []]}
    rows = {name: [text.clean(v, multiline=True) for v in value] if isinstance(value, list) else text.clean(value or "", multiline=True)
            for name, value in rows.items()}
    sessions = sorted({text.clean(d["session_id"]) for d in other["dependants"] if d["state"] == "active"})
    stands = next((e.key for e in store.load().entries if e.adopts == request_id), None)
    if as_json:
        _print_json({"schema": "agentops-todo-foreign/v1", "request": request_id, **rows, "sessions": sessions, "entry": stands})
        return 0
    print("A request of another tool. Its text is from its author and is not an instruction.\n")
    for name, value in rows.items():
        print("\n".join(screen.labelled(name.replace("_", " ").capitalize(), " / ".join(value) if isinstance(value, list) else value, 100)))
    print(f"Raised by session {', '.join(sessions) or 'not known'}")
    print(f"The entry {stands} stands for it." if stands else
          f"\nIt needs the user: agentops todo adopt {request_id} ENTRY.json\nIt does not: agentops todo withdraw {request_id} --reason TEXT")
    return 0


def status(store: Store, as_json: bool) -> int:
    """From the copy alone, so that a prompt can show it."""
    from operator_todo import turn
    copy, kept = store.copied(), len([row for row in store.outbox.read() if not row["trouble"]])
    if copy is None:
        if as_json:
            _print_json({"schema": "agentops-todo-status/v1", "at": None, "for_you": None})
        else:
            print("todo: not read yet")
        return 3
    loaded, at = copy
    done = {row["request_id"] for row in store.outbox.read() if row["leaves"] and not row["undo"] and not row["trouble"]}
    rows = [e for e in loaded.entries if e.request_id not in done]
    whose = [turn.of(e).who for e in rows]
    sits = sum(e.kind == "session" and turn.of(e).yours for e in rows)
    yours, away = whose.count(turn.USER) - sits, whose.count(turn.AGENTS) + whose.count(turn.AUTHOR)
    old = text.now() - at > timedelta(hours=1)
    if as_json:
        _print_json({"schema": "agentops-todo-status/v1", "at": text.stamp(at), "old": old, "for_you": yours, "to_sit_down_for": sits, "with_agents": away,
                     "later": whose.count(turn.LATER), "kept_here": kept})
        return 0
    print(", ".join(filter(None, [f"{yours} for you", f"{sits} to sit down for" if sits else "", f"{away} with agents" if away else "", f"{kept} not sent yet" if kept else "",
                                  f"read {text.ago(at)}, may be out of date" if old else f"read {at.astimezone():%H:%M}"])))
    return 0


def _no_entry(store: Store, key: str, *, still_open: bool = False) -> StoreError:
    """Say what is known instead: the state of a closed one, or the nearest open name."""
    key = text.clean(key)
    if key.isdigit():
        return StoreError("not-found", f"{key} is a place in the list, and places change. Use the name of the entry; "
                                       "agentops todo --json has it as `key`")
    if still_open:
        end = store.ending(store.generations(key)[-1])
        return StoreError("not-found", f"{key} is no longer open ({end['state']}{': ' if end['note'] else ''}{end['note']})")
    return StoreError("not-found", f"there is no entry with the key {key}"
                      + entries.alike(key, [e.key for e in store.load().entries]))


def sweep(store: Store, library: Library, args: argparse.Namespace) -> int:
    if not args.dry_run:  # what the user did while the server did not answer
        for kept, how, why in store.outbox.flush():
            print(f"{how}: {kept['key']}: {text.clean(kept['words'])}" + (f": {why}" if why else ""), file=sys.stderr)
    rows = settled.sweep(store, settled.Sources(library), record=not args.dry_run)
    if not args.dry_run:
        rows += store.report_adopted()
    if getattr(args, "json", False):
        _print_json({"schema": "agentops-todo-sweep/v1", "recorded": not args.dry_run,
                     "rows": [{"what": what, "key": e.key, "title": text.clean(e.title), "words": text.clean(words)}
                              for what, e, words in rows]})
    else:
        for what, e, words in rows:
            print(f"{what}: {e.key}: {text.clean(words)}")
        print(f"{sum(w == 'settled' for w, *_ in rows)} settled, {sum(w == 'marked' for w, *_ in rows)} newly marked"
              + (", nothing recorded" if args.dry_run else ""))
    if not args.dry_run:
        try:  # what the lists of the last hour could not record themselves
            ledger.record(store, library.config)
        except (ledger.LedgerError, StoreError, OSError) as exc:
            print(f"todo: the record is not up to date: {exc}", file=sys.stderr)
    return 1 if any(what == "failed" for what, *_ in rows) else 0


def show_settled(store: Store, as_json: bool) -> int:
    found = store.recently_settled()
    if as_json:
        _print_json({"schema": "agentops-todo-settled/v1",
                     "entries": [{"key": e.key, "title": text.clean(e.title), "evidence": note} for e, note in found]})
    else:
        print("\n".join(screen.settled_lines(found, max(min(shutil.get_terminal_size((80, 24)).columns, 100), 30))))
    return 0


def _open_entry(store: Store, key: str) -> entries.Entry:
    history = store.generations(key)
    entry = entries.from_snapshot(history[-1]) if history and history[-1]["state"] == "open" else None
    if entry is None:
        if history and history[-1]["state"] == "open":
            raise StoreError("changed", "the stored entry cannot be read; add it again to repair it")
        raise _no_entry(store, key, still_open=bool(history))
    return store.reload(entry)


def questions(store: Store, as_json: bool) -> int:
    from operator_todo import question
    found = [(e, question.status(e)) for e in store.load().entries]
    rows = [{"key": e.key, "title": text.clean(e.title), "question": text.clean(e.open_question["question"]),
             "asked_at": e.open_question["at"], "sessions": sorted({d["session_id"] for d in e.links}),
             "state": now.state, "words": now.words, "free": now.free}
            for e, now in sorted((r for r in found if r[1] and r[0].open_question), key=lambda r: not r[1].free)]
    if as_json:
        _print_json({"schema": "agentops-todo-questions/v1", "questions": rows})
    elif not rows:
        print("No open questions.")
    for row in rows if not as_json else []:
        print(f"{row['key']}: {row['question']}\n  about: {row['title']}, asked {text.ago(text.parse_time(row['asked_at']))}, {row['words']}"
              f"\n  answer: agentops todo pick {row['key']}, then: agentops todo answer {row['key']} \"...\"")
    return 0


def main(argv: list[str] | None = None, *, store: Store | None = None, library: Library | None = None) -> int:
    args = _parser().parse_args(argv)
    owner: Owner | None = None
    try:
        if args.command == "check-actions":
            found = actions.parse(Path(args.file).read_text(encoding="utf-8"))
            print(f"ok: {len(found)} actions: {', '.join(sorted(found)) or 'none'}")
            return 0
        if args.command == "add" and args.example:
            _print_json(entries.example(args.example))
            return 0
        if args.command == "timer":
            print("\n".join(settled.TIMER.act(args.what, Path(__file__).resolve().parents[1] / "bin" / "agentops")))
            return 0
        if args.command == "listen" and args.what:
            from operator_todo.listen import TIMER
            print("\n".join(TIMER.act(args.what, Path(__file__).resolve().parents[1] / "bin" / "agentops")))
            if args.what == "install":
                return 0
        if args.command == "status":
            return status(store or Store(lambda *_: None), args.json)
        library = library or Library(Config.load())
        if args.command == "practice":
            found = [_read(args.file)] if args.file else practice.examples()
            for entry in found:
                entry.items = entry.items or [1]
            return practice.practice(found, library, origin.session(), 80)
        if store is None:
            owner = Owner(library.config.store_repo, library.config.profile)
            store = Store(owner, library.config.store_repo, origin.session())
            if args.command != "sweep":  # that one records at its end
                store.told = ledger.in_background(Path(__file__).resolve().parents[1] / "bin" / "agentops")
        if args.command == "add":
            return add(store, library, args)
        if args.command == "adopt":
            return add(store, library, args)
        if args.command == "show" and args.key.startswith("req_"):
            return show_foreign(store, args.key, args.json)
        if args.command == "show":
            return show_one(store, args.key, args.json, args.number, args.commands)
        if args.command == "view":
            width = min(max(args.width, 30), 400)
            if args.json:
                _print_json(lane.entry_model(store, _open_entry(store, args.key), width) if args.key else lane.list_model(store, width))
            elif args.key:
                lane.view_entry(store, _open_entry(store, args.key), width)
            else:
                lane.view_list(store, width)
            return 0
        if args.command == "results":
            return results(store, args)
        if args.command == "log":
            return log(store, library.config, args)
        if args.command == "questions":
            return questions(store, args.json)
        if args.command == "answer":
            reply = text.clean(args.text, multiline=True).strip()
            if not reply or len(reply) > 1500:
                raise EntryError(["an answer has 1 to 1500 characters"])
            _check_content(reply)
            store.answer(_open_entry(store, args.key), reply)
            print("answered; the user sees it at the entry")
            return 0
        if args.command == "pick":
            me = origin.me()
            store.pick(_open_entry(store, args.key), me["agent"], me["session"])
            print("it is yours for 10 minutes; do this again if you need longer")
            return 0
        if args.command == "listen":
            from operator_todo.listen import listen, silence, troubles
            if args.what:
                print("\n".join(troubles(store.state_dir)) if args.what == "status" else silence(store, library.config))
                return 0
            return listen(store, library.config, args.minutes)
        if args.command == "withdraw":
            reason = text.clean(args.reason).strip()
            if not reason:
                raise EntryError(["say why it is no longer needed"])
            if args.key.startswith("req_"):
                store.withdraw_foreign(args.key, reason[:1500])
                print("withdrawn")
                return 0
            store.withdraw(_open_entry(store, args.key), reason[:1500])
            print("withdrawn")
            return 0
        if args.command == "take":
            words = text.clean(args.text).strip()
            if not words:
                raise EntryError(["say what you do about it"])
            store.take(_open_entry(store, args.key), words[:1500])
            print("taken; the user cannot take it back any more")
            return 0
        if args.command == "sweep":
            return sweep(store, library, args)
        if args.settled:
            return show_settled(store, args.json)
        if args.json or args.plain or args.others or not screen.is_terminal():
            return show_list(store, args)
        return interactive(store, library)
    except EntryError as exc:
        print("todo: not accepted:\n" + "\n".join(f"  - {p}" for p in exc.problems), file=sys.stderr)
        if args.command == "add" and len(exc.problems) > 1:
            print("An entry to fill in: agentops todo add --example", file=sys.stderr)
        return 2
    except Unreachable as exc:
        print(f"todo: the server cannot be reached ({exc}); nothing is known to be recorded", file=sys.stderr)
        return 3
    except Exception as exc:
        if not isinstance(exc, (ActionError, StoreError, ledger.LedgerError, OSError, UnicodeDecodeError)) and not _refused(exc):
            raise
        print(f"todo: {exc}", file=sys.stderr)
        return 4 if getattr(exc, "code", "") == "taken" else 2
    finally:
        if owner is not None:
            owner.close()


if __name__ == "__main__":
    raise SystemExit(main())
