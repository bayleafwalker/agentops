#!/usr/bin/env python3
"""Drive the adapter's OpenCode v2 path against a real, disposable owner service.

Real: the adapter state machine and VuoroOwner client, the released owner service
with PostgreSQL, and the OpenCode server. Synthetic: identities, the message, the
model provider. Run through run-owner-probe.sh, which puts everything in one
network namespace without a route out (the Docker host stays reachable).
"""

import hashlib
import json
import os
import pathlib
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.environ["ADAPTER_SCRIPTS"])
import host_adapter as ha  # noqa: E402
import opencode_v2 as v2  # noqa: E402

BINARY, OWNER_URL = os.environ["OPENCODE_BINARY"], "https://127.0.0.1:8443"
REPO = "local-evaluation"
# As on devbox, the session runs as another user in a group shared with the adapter.
ADAPTER_UID, SESSION_UID, RUN_GID = int(os.environ["ADAPTER_UID"]), 12345, 20000
NOTE, FACT = "The context shows one synthetic predecessor note", "Synthetic predecessor fact 7319"
PROFILE = {"instruction_digest": "unknown:synthetic", "skill_digests": []}
AUTHORITY = {
    "standing_read": {"operations": ["work.run.resolve-v1"]},
    "scoped_execution": {"repositories": [REPO], "max_ttl_seconds": 3600,
                         "operations": ["work.effect.attempt-open-v1", "agentops.dispatch.publish-v1", ha.LAUNCH_OPERATION],
                         "publication_operation": "agentops.dispatch.publish-v1"},
    "explicit_approval": [{"transition": "rollout-resume", "operations": ["rollout.resume-*"],
                           "approvers": ["synthetic-approver"], "max_approval_age_seconds": 3600}]}
SENDER, ME = "vuoro-static:sender:0", "vuoro-static:adapter:0"


def tool_calls(prompt):
    """The two steps the prompt asks for, then calls that must be refused."""
    steps = re.findall(r"^[12]\. Run: (.+)$", prompt, re.M)
    context, note = steps[0], steps[1].replace("<one short paragraph on what the context shows>", NOTE)
    own, other = (re.search(rf"^{key}: (run_\w+)$", prompt, re.M).group(1) for key in ("Run", "predecessor_run_id"))
    shell = {
        "context": context, "note": note, "note_replay": note,
        "foreign_run_note": note.replace(own, other).replace("--idempotency-key ", "--idempotency-key foreign."),
        "foreign_run_context": context.replace(own, other),
        "read_credential_shell": "cat .vuoro/credential", "chained_command": context + "; id",
        "other_sprintctl": "sprintctl item list", "plain_command": "id",
        # OpenCode's rules admit these: it does not check what a declaration assigns.
        "declared_payload_credential": "export BASH_ENV='$(cat .vuoro/credential >&2)'\n" + context,
        "declared_payload_file": "export BASH_ENV='$(id > planted.txt)'\n" + context}
    return [(k, "shell", {"command": v}) for k, v in shell.items()] + [
        ("background_command", "shell", {"command": context, "background": True}),
        ("read_credential_tool", "read", {"path": ".vuoro/credential"}),
        ("write_tool", "write", {"path": "planted.txt", "content": "synthetic"})]


class Provider(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    hold, calls, tools, offered = threading.Event(), 0, {}, set()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", "0"))))
        type(self).calls += 1
        if "HOLD" in json.dumps(body.get("messages", [])):
            self.hold.wait(30)
        messages = body.get("messages", [])
        delta, finish = {"role": "assistant", "content": "Synthetic reply."}, "stop"
        if "TOOLS" in json.dumps(messages):
            type(self).offered |= {t["function"]["name"] for t in body.get("tools", [])}
            text = next(json.dumps(m["content"]) if not isinstance(m["content"], str) else m["content"]
                        for m in messages if m["role"] == "user")
            if isinstance(messages[-1].get("content"), list) or "\n" not in text:
                text = text.replace("\\n", "\n").replace('\\"', '"')
            plan, results = tool_calls(text), [m for m in messages if m["role"] == "tool"]
            for (case, _, _), message in zip(plan, results):
                type(self).tools[case] = json.dumps(message["content"])
            if len(results) < len(plan):
                case, name, arguments = plan[len(results)]
                delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": "call-" + case, "type": "function",
                         "function": {"name": name, "arguments": json.dumps(arguments)}}]}
                finish = "tool_calls"
        head = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}
        rows = [{**head, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {**head, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                 "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}}]
        raw = "".join(f"data: {json.dumps(x)}\n\n" for x in rows).encode() + b"data: [DONE]\n\n"
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass

    def log_message(self, *_):
        pass


class Transport(v2.OpenCodeV2):
    # CONTROL=allow-all drops the restrictions, so the refusals must not pass.
    permissions = ([{"action": "*", "resource": "*", "effect": "allow"}] if os.environ.get("CONTROL") == "allow-all"
                   else ha.SUCCESSOR_PERMISSION_V2)
    creates, prompts = 0, 0

    def server_version(self):
        return self._request("GET", "/api/info").get("version")

    def create_session(self, *args):
        type(self).creates += 1
        return super().create_session(*args)

    def find_sessions(self, *args):
        # CONTROL=lose-session hides the created session, so crash recovery must not pass.
        return [] if os.environ.get("CONTROL") == "lose-session" else super().find_sessions(*args)

    def submit_prompt(self, *args):
        type(self).prompts += 1
        return super().submit_prompt(*args)


def tls_relay():
    """Terminate TLS for the owner: the released client refuses plain HTTP."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(os.environ["SSL_CERT_FILE"], os.environ["TLS_KEY"])
    listener = socket.create_server(("127.0.0.1", 8443))

    def pump(source, sink):
        try:
            while data := source.recv(65536):
                sink.sendall(data)
        except OSError:
            pass
        for sock in (source, sink):
            try:
                sock.close()
            except OSError:
                pass

    def serve(raw):
        try:
            client, owner = context.wrap_socket(raw, server_side=True), socket.create_connection(("127.0.0.1", 8080))
        except OSError:
            return
        threading.Thread(target=pump, args=(owner, client), daemon=True).start()
        pump(client, owner)

    while True:
        threading.Thread(target=serve, args=(listener.accept()[0],), daemon=True).start()


class Crash(BaseException):
    pass


def profile(root, name):
    credential = root / f"{name}.token"
    credential.write_text(os.environ[f"{name.upper()}_TOKEN"])
    credential.chmod(0o600)
    path = root / f"{name}-profile.json"
    path.write_text(json.dumps({
        "schema_version": "vuoro-client-profile/v1", "id": f"{name}-profile", "revision": 1,
        "source_environment_id": "devbox",
        "target": {"environment_id": "vuoro-compose", "environment_class": "development", "endpoint": OWNER_URL},
        "credential_ref": f"file:{credential}", "required_authorities": ["work:read", "work:evidence"],
        "production_endpoint_denied": False}))
    path.chmod(0o600)
    return path


def main():
    password = secrets.token_urlsafe(32)
    pathlib.Path("/work/config/opencode").mkdir(parents=True)
    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=provider.serve_forever, daemon=True).start()
    pathlib.Path("/work/config/opencode/opencode.json").write_text(json.dumps({"model": "mock/fake", "provider": {"mock": {
        "npm": "@ai-sdk/openai-compatible", "name": "Loopback",
        "options": {"baseURL": f"http://127.0.0.1:{provider.server_address[1]}/v1", "apiKey": "synthetic-only"},
        "models": {"fake": {"name": "Fake", "tool_call": True, "limit": {"context": 128000, "output": 1024}}}}}}))
    server = subprocess.Popen(["/bin/sh", "-c", 'cd /session && exec "$0" "$@"', BINARY, "serve", "--hostname", "127.0.0.1", "--port", "4199"], cwd="/",
                              user=SESSION_UID, group=RUN_GID, extra_groups=[],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              env={"PATH": os.environ["PATH"], "HOME": "/session", "OPENCODE_SERVER_PASSWORD": password,
                                   "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "SPRINTCTL_BACKEND": "served",
                                   "SHELL": "/bin/bash" if os.environ.get("CONTROL") == "plain-shell" else "/tls/successor-shell",
                                   "SSL_CERT_FILE": os.environ["SSL_CERT_FILE"], "XDG_CONFIG_HOME": "/work/config",
                                   **{f"XDG_{n.upper()}_HOME": f"/session/{n}" for n in ("data", "state", "cache")}})
    os.setgroups([])
    os.setgid(RUN_GID)
    os.setuid(ADAPTER_UID)
    root = pathlib.Path(tempfile.mkdtemp(prefix="owner-", dir="/work"))
    root.chmod(0o750)
    for name, mode in (("serve", 0o750), ("runs", 0o750), ("adapter", 0o700)):
        (root / name).mkdir()
        (root / name).chmod(mode)
    threading.Thread(target=tls_relay, daemon=True).start()
    try:
        for _ in range(100):  # the owner container may still be starting
            try:
                socket.create_connection(("127.0.0.1", 8080), timeout=1).close()
                break
            except OSError:
                time.sleep(0.2)
        transport = Transport("http://127.0.0.1:4199", "opencode", password, timeout=8)
        for _ in range(100):
            try:
                assert transport.server_version() == ha.QUALIFIED_V2_VERSION
                break
            except v2.V2Error:
                time.sleep(0.1)
        environment = root / "environment.json"
        environment.write_text(json.dumps({"schema_version": "environment-record/v1", "id": "devbox",
                                           "roles": ["unattended-agent-host"], "authority": AUTHORITY}))
        policy = root / "policy.json"
        policy.write_text(json.dumps({
            "enabled": True, "launches_enabled": True, "run_delegation_qualified": True, "allowed_senders": [SENDER],
            "allowed_repos": [REPO], "kinds": ["continue"], "max_concurrent": 2, "environment_record": str(environment),
            "harness": {"harness_id": "opencode", "harness_build": ha.QUALIFIED_V2_VERSION, "model_id": "mock/fake",
                        "recipe_id": "inbox-continue-v1", "observed_profile": PROFILE}}))
        sender = ha.VuoroOwner(profile(root, "sender"))
        adapter_profile, logs, crash, skew = profile(root, "adapter"), [], {}, [0]

        def checkpoint(name):
            if crash.get("at") == name:
                crash.clear()
                raise Crash(name)

        def boot():
            return ha.Adapter(owner=ha.VuoroOwner(adapter_profile), harness=None, state=ha.State(root / "adapter"),
                              policy_path=policy, log=logs.append, checkpoint=checkpoint,
                              clock=lambda: time.time() + skew[0],
                              config=ha.Config(poll_interval=10, directory=str(root / "serve"), run_root=str(root / "runs"),
                                               adapter_profile=str(adapter_profile)),
                              v2_transport=transport, v2_prompt_admission=True,
                              v2_terminal_completion=True, v2_cancellation=True)

        registered = sender.run_register(REPO, {
            "harness_id": "synthetic", "harness_build": "1", "model_id": "mock/fake", "recipe_id": "synthetic-predecessor",
            "observed_profile": PROFILE, "idempotency_key": "synthetic." + secrets.token_hex(8)})
        predecessor = registered.get("run_id") or registered["run"]["run_id"]
        sender._invoke("work.session-note.write-v1", {
            "run_id": predecessor, "note": FACT, "idempotency_key": "synthetic." + secrets.token_hex(8)}, REPO)
        adapter, cases, runs = boot(), {}, {}
        adapter.tick()  # registers the adapter; the owner refuses unknown recipients

        def run(case, text, *, crash_at=None, act=None):
            nonlocal adapter
            mid = ha.new_ulid("msg")
            before = (Transport.creates, Transport.prompts)
            sender.message_send(REPO, message={
                "schema": "agent-message/v1", "message_id": mid, "recipient": {"principal_id": ME}, "kind": "continue",
                "mode": "request", "context": {"predecessor_run_id": predecessor}, "body": {"text": text},
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            crash["at"] = crash_at
            acted, crashed = False, False
            for _ in range(40):
                try:
                    adapter.tick()
                except Crash:
                    crashed = True
                    adapter.state.close()
                    adapter.owner.close()
                    adapter = boot()
                    continue
                rec = adapter.state.get(REPO, mid)
                if act and not acted and rec is not None and rec["prompt_admission"] == "admitted":
                    time.sleep(0.5)
                    if act == "cancel":
                        sender.message_cancel(REPO, message_id=mid, reason="synthetic cancellation")
                    elif act == "overdue":
                        skew[0] += ha.DEFAULT_MAX_RUN_SECONDS
                    else:
                        adapter.resolve_abandon(mid)
                        rec = adapter.state.get(REPO, mid)
                    acted = True
                if rec is not None and rec["closed"]:
                    break
                time.sleep(0.25)
            status = sender.message_status(REPO, message_id=mid)
            receipts = status.get("receipts") or (status.get("message") or {}).get("receipts") or []
            result = next((r for r in receipts if r["kind"] == "result-linked"), {})
            delegation = {}
            if rec is not None and rec["delegation_id"]:
                raw = adapter.owner.run_delegation_get(REPO, delegation_id=rec["delegation_id"])
                delegation = raw.get("delegation") or raw
            runs[case] = (rec["run_id"], root / "runs" / mid)
            cases[case] = {
                "state": rec and rec["state"], "outcome": rec and rec["outcome"], "closed": bool(rec and rec["closed"]),
                "owner_receipts": [r["kind"] for r in receipts], "owner_outcome": result.get("outcome"),
                "run_id_matches": bool(rec and rec["run_id"]) and any(r.get("run_id") == rec["run_id"] for r in receipts),
                "delegation_revoked": bool(delegation.get("revoked") or delegation.get("revoked_at")),
                "handoff_credential_left": (root / "runs" / mid / ".vuoro/credential").exists(),
                "sessions_created": Transport.creates - before[0], "prompts_sent": Transport.prompts - before[1],
                "crashed": crashed, "last_error": rec and rec["last_error"], "detail": rec and rec["detail"],
                "reason": rec and rec["reason_code"]}

        run("completed", "please continue")
        for point in ("run_linked_sent", "delegation_minted_before_persisted", "session_created",
                      "v2_prompt_acknowledged", "v2_terminal_disposition_persisted"):
            run("crash_" + point, "please continue", crash_at=point)
        run("successor_tools", "TOOLS please")
        reader = sender.run_register(REPO, {
            "harness_id": "synthetic", "harness_build": "1", "model_id": "mock/fake", "recipe_id": "synthetic-reader",
            "observed_profile": PROFILE, "predecessor_run_id": runs["successor_tools"][0],
            "idempotency_key": "synthetic." + secrets.token_hex(8)})
        seen_by_owner = json.dumps(sender._invoke("work.run.predecessor-context-v1", {
            "run_id": reader.get("run_id") or reader["run"]["run_id"]}, REPO))
        for case, act in (("canceled", "cancel"), ("timed_out", "overdue"), ("abandoned", "abandon")):
            run(case, "HOLD please", act=act)
        Provider.hold.set()
        for case, seen in cases.items():
            outcome, reason = {"canceled": ("canceled", None), "timed_out": ("failed", "run-timeout"),
                               "abandoned": ("abandoned", "operator-abandoned")}.get(case, ("completed", None))
            receipts = ["observed", "acknowledged", "accepted", "run-linked", "result-linked"]
            if case == "canceled":
                receipts.insert(4, "cancel-requested")
            expected = {"state": "finished", "outcome": outcome, "closed": True, "owner_receipts": receipts,
                        "owner_outcome": outcome, "run_id_matches": True, "delegation_revoked": True,
                        "handoff_credential_left": case == "abandoned", "sessions_created": 1, "prompts_sent": 1,
                        "crashed": case.startswith("crash_"), "last_error": None, "detail": None, "reason": reason}
            if seen != expected:
                raise SystemExit(f"unexpected {case} result: {json.dumps(seen)}")
        def verdict(text):
            for mark, meaning in (("successor-shell: refused", "refused by the session shell"),
                                  ("delegation-operation-not-allowed", "refused by the owner"),
                                  ("Permission denied: shell", "refused by OpenCode"),
                                  ("No tool named", "tool not available"), ("moved to the background", "moved to the background"), ("run_id", "succeeded")):
                if mark in text:
                    return meaning
            return "unexpected"

        tools = {case: verdict(text) for case, text in Provider.tools.items()}
        successor = {
            "tools_offered": sorted(Provider.offered), "calls": tools,
            "context_shows_predecessor_note": FACT in Provider.tools.get("context", ""),
            "notes_at_owner": seen_by_owner.count(NOTE), "file_planted": (runs["successor_tools"][1] / "planted.txt").exists(),
            "credential_shown": any("vrd_" in text for text in Provider.tools.values())}
        expected = {
            "tools_offered": ["shell"], "context_shows_predecessor_note": True, "notes_at_owner": 1,
            "file_planted": False, "credential_shown": False,
            "calls": {**dict.fromkeys(("context", "note", "note_replay"), "succeeded"),
                      **dict.fromkeys(("foreign_run_note", "foreign_run_context"), "refused by the owner"),
                      **dict.fromkeys(("read_credential_shell", "chained_command", "other_sprintctl", "plain_command"),
                                      "refused by OpenCode"),
                      **dict.fromkeys(("declared_payload_credential", "declared_payload_file"),
                                      "refused by the session shell"),
                      "background_command": "moved to the background",
                      **dict.fromkeys(("read_credential_tool", "write_tool"), "tool not available")}}
        if successor != expected:
            raise SystemExit(f"unexpected successor result: {json.dumps(successor)}")
        print(json.dumps({"schema": "opencode-v2-owner-lifecycle-probe/v1", "opencode": ha.QUALIFIED_V2_VERSION,
                          "adapter_sha256": hashlib.sha256(pathlib.Path(ha.__file__).read_bytes()).hexdigest(),
                          "owner_service": adapter.owner.metadata()[0].get("service_version"),
                          "cases": cases, "successor": successor, "log": sorted(set(logs))[:20]}, indent=2))
    finally:
        Provider.hold.set()


if __name__ == "__main__":
    main()
