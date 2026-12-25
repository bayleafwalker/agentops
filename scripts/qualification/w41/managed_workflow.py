"""W41-R5: what provider workflow events do and do not say about owner work.

Synthetic events use the documented shapes and terminal meanings of Claude
Managed Agents workflow runs and OpenAI Agents API sessions (reviewed
2026-12-23). `assess` is a fixture reader, not an orchestration engine: it
turns provider events plus owner-held artifact bytes into named checks and
explicit gaps. It never accepts work; the Work owner does that.
"""
import hashlib
import json

REQUIRED_CHECKS = ("provider-terminal", "worker-results", "artifact-digest", "program-inspected")


def sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def event_digest(event):
    return sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode())


def anthropic_run(session="sesn_1", run="wrun_1", workers=(("sthr_1", "end_turn"), ("sthr_2", "end_turn")),
                  result="completed"):
    """`end_turn` and `retries_exhausted` are stop reasons; None means no terminal event was seen."""
    events = [{"type": "workflow_run.created", "id": f"sevt_{run}_created", "workflow_run_id": run,
               "name": "fixture", "phases": []}]
    for thread, stop in workers:
        events.append({"type": "session.thread_created", "id": f"sevt_{thread}_created", "workflow_run_id": run,
                       "session_thread_id": thread, "agent_name": "worker"})
        if stop:
            events.append({"type": "session.thread_status_idle", "id": f"sevt_{thread}_idle", "session_thread_id": thread,
                           "stop_reason": {"type": stop}})
    if result:
        events.append({"type": "workflow_run.status_ended", "id": f"sevt_{run}_ended", "workflow_run_id": run,
                       "result": {"type": result}})
    return {"provider": "anthropic", "session": session, "run": run, "events": events}


def openai_run(session="as_1", turn="turn_1", workers=(("sub_1", "completed"), ("sub_2", "completed")),
               result="completed"):
    """A subagent appears only through its own turn events; `started` stands for one with no end."""
    events = [{"type": "agent.session.turn.started", "event_id": f"evt_{turn}_started",
               "turn": {"id": turn, "subagent_id": None}}]
    for worker, status in workers:
        events.append({"type": f"agent.session.turn.{status or 'started'}", "event_id": f"evt_{worker}",
                       "turn": {"id": f"{turn}_{worker}", "subagent_id": worker}})
    if result:
        events.append({"type": f"agent.session.turn.{result}", "event_id": f"evt_{turn}_{result}",
                       "turn": {"id": turn, "subagent_id": None}})
    return {"provider": "openai", "session": session, "run": turn, "events": events}


def read(stream):
    """(terminal, {worker: state}) with unknown kept distinct from success."""
    terminal, workers = None, {}
    for event in stream["events"]:
        kind = event["type"]
        if stream["provider"] == "anthropic":
            if kind == "workflow_run.status_ended":
                terminal = event["result"]["type"]
            elif kind == "session.thread_created":
                workers.setdefault(event["session_thread_id"], "unknown")
            elif kind == "session.thread_status_idle":
                workers[event["session_thread_id"]] = "ended" if event["stop_reason"]["type"] == "end_turn" else "failed"
        else:
            worker, status = event["turn"]["subagent_id"], kind.rsplit(".", 1)[1]
            if worker is None:
                terminal = status if status in ("completed", "failed", "cancelled") else terminal
            else:
                workers[worker] = {"completed": "ended", "started": "unknown"}.get(status, "failed")
    return terminal, workers


def worker_claim(stream, report_id=None):
    """The `worker-results` check as an evidence claim: a failed worker denies it, a
    silent or unseen one leaves it unknown (None), and only a full set confirms it."""
    states = set(read(stream)[1].values())
    confirms = False if "failed" in states else True if states == {"ended"} else None
    return {"claim_type": "observation", "subject": "worker-results", "grant_id": None, "freshness": None,
            "confirms": confirms, "detail": {"report_id": report_id} if report_id else {}}


# TS-18 inputs the synthetic sources do not supply. The session reference and artifact
# digest they do supply sit beside these in each record.
UNSUPPLIED = {"provider_build": "unknown", "rubric_revision": "unknown",
              "instruction_digest": "unknown", "assurance_level": "unknown"}


def assess(stream, claimed_digest, artifact, program=None, trust_provider_terminal=False):
    """Named checks for the Work owner plus the gaps they leave.

    `trust_provider_terminal` removes the control under test: it is the
    shortcut in which "the workflow completed" is reported as every check passed.
    """
    terminal, workers = read(stream)
    observed = sha256(artifact) if artifact is not None else None
    results = {
        "provider-terminal": terminal == "completed",
        "worker-results": bool(workers) and all(state == "ended" for state in workers.values()),
        "artifact-digest": observed is not None and observed == claimed_digest,
        "program-inspected": program is not None}
    if trust_provider_terminal and terminal == "completed":
        results = dict.fromkeys(results, True)
    gaps = [f"worker {name}: {state}" for name, state in sorted(workers.items()) if state != "ended"]
    if not workers:
        gaps.append("no worker thread was observed")
    if terminal is None:
        gaps.append("no terminal workflow event was observed")
    if program is None:
        gaps.append("workflow program: not inspectable")
    if observed != claimed_digest:
        gaps.append("artifact bytes do not match the claimed digest")
    return {
        "outcome": "succeeded" if terminal == "completed" else "failed",
        "checks": [{"name": name, "status": "passed" if ok else "failed"} for name, ok in results.items()],
        "payload": {
            "provider": stream["provider"], "provider_session": stream["session"], "provider_run": stream["run"],
            **UNSUPPLIED,
            "provider_terminal": terminal or "unknown", "workers": workers, "gaps": gaps,
            "artifact": {"claimed": claimed_digest, "observed": observed},
            "program": sha256(program) if program is not None else "unknown"}}
