#!/usr/bin/env python3
"""Exercise the local capsule handoff with synthetic inventory observations."""

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
SOURCES = {
    "source-a.txt": "The sample inventory includes red, blue and green bins.\n",
    "source-b.txt": "The blue bin was counted twice; the red bin was not counted.\n",
}
TASK = "Inventory the sample and distinguish trustworthy counts from unresolved observations."
FORMAT = "Respond with one JSON object. Use only the supplied synthetic data. Use no tools."
MODELS = {"codex": "gpt-6-luna", "claude": "claude-sonnet-5-5"}
OWNER = "synthetic-inventory-owner"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def command(args, *, cwd=HERE, stdin="", timeout=30):
    result = subprocess.run(
        args, cwd=cwd, input=stdin.encode("utf-8"), capture_output=True, timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError(f"{args[0]} exited {result.returncode}")
    return result.stdout


def agent(stage, mode, directory, source, recovered=None):
    if stage == "codex":
        prompt = f"""{FORMAT}
{TASK} Prepare an unfinished checkpoint from source A only.
Return keys bins (the listed colors as an array) and count_evidence (one of absent, present).
Source A: {source}"""
    else:
        prompt = f"""{FORMAT}
{TASK} Finish the task using the stored partial observation and source B.
Return an observations object mapping each observed bin to one of duplicated, missing,
unknown, counted. Return a supported_counts object with only trustworthy numeric counts.
Return a sentences array of two entries, each an object with text (one complete sentence)
and source (source-a.txt for the inventory and source-b.txt for the counting observations).
Stored checkpoint data: {recovered.decode('utf-8')}
Source B: {source}"""
    if mode == "smoke":
        if stage == "codex":
            return {"bins": ["red", "blue", "green"], "count_evidence": "absent"}
        observations = dict.fromkeys(json.loads(recovered)["checkpoint"]["bins"], "unknown")
        observations.update(blue="duplicated", red="missing")
        return {
            "observations": observations,
            "supported_counts": {},
            "sentences": [
                {"text": "The sample lists red, blue and green bins.", "source": "source-a.txt"},
                {"text": "The blue bin was counted twice and the red bin was not counted.",
                 "source": "source-b.txt"},
            ],
        }

    if stage == "codex":
        output = command([
            "codex", "exec", "--model", MODELS[stage], "--ignore-user-config", "--ignore-rules",
            "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral", "--json",
            "--disable", "shell_tool", "--disable", "unified_exec", "--disable", "hooks",
            "--disable", "shell_snapshot", "--disable", "plugins", "--disable", "multi_agent",
            "-c", 'web_search="disabled"', "-c", 'approval_policy="never"', "-",
        ], cwd=directory, stdin=prompt, timeout=120)
        events = [json.loads(line) for line in output.splitlines()]
        items = [event["item"] for event in events if event["type"] == "item.completed"]
        require(all(item["type"] in {"reasoning", "agent_message"} for item in items),
                "Codex emitted a tool event")
        messages = [item["text"] for item in items if item["type"] == "agent_message"]
        require(messages and events[-1]["type"] == "turn.completed", "Codex turn did not complete")
        return json.loads(messages[-1])

    output = command([
        "claude", "--print", "--model", MODELS[stage], "--safe-mode", "--restricted",
        "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--disable-slash-commands", "--no-session-persistence", "--no-chrome",
        "--permission-prompts", "none", "--output-format", "json", "--system-prompt", FORMAT,
    ], cwd=directory, stdin=prompt, timeout=120)
    result = json.loads(output)
    require(not result["is_error"] and result["num_turns"] == 1, "Claude turn did not complete")
    return json.loads(result["result"])


def check_partial(partial):
    require(
        set(partial) == {"bins", "count_evidence"}
        and sorted(partial["bins"]) == ["blue", "green", "red"]
        and partial["count_evidence"] == "absent",
        "partial observation failed the inventory oracle",
    )


def check_answer(answer):
    require(
        set(answer) == {"observations", "supported_counts", "sentences"}
        and answer["observations"] == {"blue": "duplicated", "green": "unknown", "red": "missing"}
        and answer["supported_counts"] == {},
        "completed observation failed the counting oracle",
    )
    require(len(answer["sentences"]) == 2, "expected two cited sentences")
    for sentence, source in zip(answer["sentences"], SOURCES, strict=True):
        text = sentence["text"]
        require(set(sentence) == {"text", "source"} and sentence["source"] == source
                and 12 <= len(text) <= 350 and "\n" not in text and text.endswith(".")
                and text.count(".") == 1 and not any(char.isdigit() for char in text),
                "a citation or sentence failed the answer oracle")
    inventory, counting = (sentence["text"].lower() for sentence in answer["sentences"])
    require(all(color in inventory for color in ("red", "blue", "green"))
            and "blue" in counting and "red" in counting
            and any(word in counting for word in ("twice", "double", "duplicate"))
            and any(word in counting for word in ("not counted", "missed", "no observation", "uncounted")),
            "the two sentences did not report the expected source observations")


def checkpoint(state, sources, stage):
    return encode({
        "schema": "vuoro-task-capsule/v1",
        "objective": TASK,
        "checkpoint": state,
        "sources": sources,
        "producer": {"harness": stage},
        "assertion_scope": "client-reported",
    })


def deny(operation, expected_code, capsule_error):
    try:
        operation()
    except capsule_error as error:
        require(error.code == expected_code, f"expected refusal {expected_code}")
        return error.code
    raise RuntimeError(f"operation unexpectedly succeeded, expected {expected_code}")


def exercise(vuoro, mode):
    reference = vuoro / "tests/experiments/task_capsules/store.py"
    sys.path.insert(0, str(reference.parent.parent))
    from task_capsules.store import CapsuleError, CapsuleStore, new_token  # noqa: PLC0415

    started = datetime.now(timezone.utc).isoformat()
    sources = [{"uri": uri, "sha256": sha(content.encode("utf-8"))} for uri, content in SOURCES.items()]
    with TemporaryDirectory(prefix="capsule-operator-") as temp, TemporaryDirectory(prefix="capsule-a-") as a:
        root = Path(temp)
        store = CapsuleStore.create(root / "capsules.sqlite")
        created = store.allocate(OWNER, "continuity-allocate", ttl_seconds=900)
        capsule_id = created["capsule_id"]
        token_a = new_token()
        grant_a = store.grant(OWNER, capsule_id, "harness-a", ("write",), "continuity-grant-a", 900,
                              token=token_a)
        partial = agent("codex", mode, Path(a), SOURCES["source-a.txt"])
        check_partial(partial)
        first = checkpoint(partial, sources[:1], "codex" if mode == "native" else "synthetic-a")
        accepted_a = store.put(capsule_id, token_a, first, created["etag"], "continuity-append-a")
        require(accepted_a["head"] == 1 and accepted_a["sha256"] == sha(first), "first receipt mismatch")

        # Destroy only the experiment's scratch directory, after the process has exited.
        import shutil  # noqa: PLC0415
        shutil.rmtree(a)
        store.revoke(OWNER, capsule_id, grant_a["grant_id"])
        token_b = new_token()
        store.grant(OWNER, capsule_id, "harness-b", ("read", "write"), "continuity-grant-b", 900,
                    token=token_b)
        store = CapsuleStore(root / "capsules.sqlite")
        selected = store.get(capsule_id, token_b)
        recovered = store.checkpoint(capsule_id, token_b)
        require(not Path(a).exists() and selected == {key: accepted_a[key] for key in selected}
                and recovered == first, "B did not recover A's exact current checkpoint")

        with TemporaryDirectory(prefix="capsule-b-") as b:
            finished = agent("claude", mode, Path(b), SOURCES["source-b.txt"], recovered)
        check_answer(finished)
        second = checkpoint(finished, sources, "claude" if mode == "native" else "synthetic-b")
        deny(lambda: store.put(capsule_id, token_b, second, created["etag"], "continuity-stale"),
            "precondition-failed", CapsuleError)
        accepted_b = store.put(capsule_id, token_b, second, selected["etag"], "continuity-append-b")
        require(accepted_b["head"] == 2 and accepted_b["sha256"] == sha(second), "second receipt mismatch")
        revoked_result = deny(
            lambda: store.put(capsule_id, token_a, first, accepted_b["etag"], "continuity-late-a"),
            "not-found", CapsuleError,
        )
        require(store.get(capsule_id, token_b)["head"] == 2, "denied mutation changed the head")
        export_token = new_token()
        store.grant(OWNER, capsule_id, "owner-export-client", ("export",), "continuity-grant-export", 900,
                    token=export_token)
        exported = store.export(capsule_id, export_token)
        export_path = root / "capsule-export.json"
        export_path.write_bytes(exported)
        destination = root / "independent-store"
        verifier = ["node", str(HERE / "portable-capsule.mjs")]
        imported = json.loads(command([*verifier, "import", str(export_path), str(destination)]))
        require(imported["head"] == 2 and imported["local_incarnation_id"] != imported["source_incarnation_id"],
                "independent import did not create a fresh incarnation")
        export_path.unlink()
        for revision, expected in enumerate((first, second), 1):
            actual = command([*verifier, "read", str(destination), capsule_id, str(revision)])
            require(actual == expected, f"revision {revision} differed after independent import")
        store.delete(OWNER, capsule_id)
        deny(lambda: store.checkpoint(capsule_id, token_b), "not-found", CapsuleError)

    return {
        "mode": mode,
        "started_at": started,
        "ended_at": datetime.now(timezone.utc).isoformat(),
        "requested_models": MODELS if mode == "native" else {},
        "vuoro_revision": command(["git", "rev-parse", "HEAD"], cwd=vuoro).decode().strip(),
        "reference_store_sha256": sha(reference.read_bytes()),
        "node_verifier_sha256": sha((HERE / "portable-capsule.mjs").read_bytes()),
        "sources": sources,
        "revisions": [{"head": receipt["head"], "sha256": receipt["sha256"], "receipt_id": receipt["receipt_id"]}
                      for receipt in (accepted_a, accepted_b)],
        "export_sha256": sha(exported),
        "revoked_writer_outcome": revoked_result,
        "stale_etag_denied": True,
        "both_revisions_read_exactly_from_independent_local_import": True,
        "answer": finished,
        "scratch_removed": not root.exists(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vuoro_checkout", type=Path, help="checkout of the reviewed Vuoro reference implementation")
    parser.add_argument("--mode", choices=("smoke", "native"), default="smoke",
                        help="native sends only synthetic inputs to the two configured providers")
    args = parser.parse_args()
    print(json.dumps(exercise(args.vuoro_checkout.resolve(), args.mode), indent=2))


if __name__ == "__main__":
    main()
