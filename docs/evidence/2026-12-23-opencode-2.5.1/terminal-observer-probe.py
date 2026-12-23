#!/usr/bin/env python3
"""Run the dormant client's terminal observer against a disposable OpenCode.

Run through run-probes.py: bwrap --unshare-net, temporary HOME/XDG, a synthetic
password and a loopback fake provider. The client is bound at /tmp/opencode_v2.py.
"""

import base64
import hashlib
import importlib.util
import json
import os
import pathlib
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BINARY, VERSION = os.environ["OPENCODE_BINARY"], os.environ["OPENCODE_VERSION"]
MODULE = pathlib.Path("/tmp/opencode_v2.py")
DENY = [{"action": "*", "resource": "*", "effect": "deny"}]
SUMMARY = "Synthetic reply."
EXPECTED = {  # case: (message types, observer result, error on the idle message)
    "succeeded": (["user", "assistant", "idle"], {"status": "terminal-observed", "outcome": "succeeded"}, None),
    "interrupted": (["user", "assistant", "idle"], {"status": "terminal-observed", "outcome": "interrupted"}, None),
    "compaction": (["user", "compaction", "idle"], {"status": "terminal-observed", "outcome": "failed"}, "compaction.failed"),
}


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Provider(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    release = threading.Event()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", "0"))))
        if "HOLD" in json.dumps(body.get("messages", [])):
            self.release.wait(20)
        chunk = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}
        first = {**chunk, "choices": [{"index": 0, "delta": {"role": "assistant", "content": SUMMARY}, "finish_reason": None}]}
        last = {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}}
        raw = "".join(f"data: {json.dumps(x)}\n\n" for x in (first, last)).encode() + b"data: [DONE]\n\n"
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


def main():
    spec = importlib.util.spec_from_file_location("opencode_v2", MODULE)
    v2 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(v2)
    root = pathlib.Path(tempfile.mkdtemp(prefix="terminal-", dir="/tmp"))
    server = None
    try:
        for name in ("home", "config", "data", "state", "cache", "work"):
            (root / name).mkdir(mode=0o700)
        provider = ThreadingHTTPServer(("127.0.0.1", free_port()), Provider)
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        limits = {"large": 128000, "small": 4096}
        (root / "work/opencode.json").write_text(json.dumps({"model": "mock/large", "provider": {"mock": {
            "npm": "@ai-sdk/openai-compatible", "name": "Loopback",
            "options": {"baseURL": f"http://127.0.0.1:{provider.server_address[1]}/v1", "apiKey": "synthetic-only"},
            "models": {k: {"name": k, "tool_call": True, "limit": {"context": c, "output": 1024}} for k, c in limits.items()},
        }}}))
        password, port = secrets.token_urlsafe(32), free_port()
        server = subprocess.Popen([BINARY, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                                  cwd=root / "work", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env={"PATH": "/run/current-system/sw/bin", "HOME": str(root / "home"),
                                       "OPENCODE_SERVER_PASSWORD": password,
                                       **{f"XDG_{n.upper()}_HOME": str(root / n) for n in ("config", "data", "state", "cache")}})
        origin = f"http://127.0.0.1:{port}"
        auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()

        def get(path):
            request = urllib.request.Request(origin + path, headers={"authorization": auth})
            with urllib.request.urlopen(request, timeout=8) as response:
                return json.loads(response.read())

        for _ in range(100):
            try:
                info = get("/api/info")
                break
            except OSError:
                time.sleep(0.1)
        assert info["version"] == VERSION, info["version"]
        client = v2.OpenCodeV2(origin, "opencode", password, timeout=8)
        work, cases = str(root / "work"), {}
        for case, model in (("succeeded", "mock/large"), ("interrupted", "mock/large"), ("compaction", "mock/small")):
            sid = client.create_session(f"terminal-{case}", work, model, DENY)
            sid = sid["id"] if isinstance(sid, dict) else sid
            pid, text = f"msg_terminal_{case}", f"{case} {'HOLD' if case == 'interrupted' else 'input'}"
            if case == "compaction":  # overflow the small model's context
                text += " filler" * 4000
            client.submit_prompt(sid, pid, text)
            if case == "interrupted":
                time.sleep(1)
                client.interrupt_session(sid)
            digest, seen = hashlib.sha256(text.encode()).hexdigest(), None
            for _ in range(80):
                rows = get(f"/api/session/{sid}/message?limit=50&order=asc")["data"]
                if any(row["type"] == "idle" for row in rows):
                    break
                time.sleep(0.1)
            try:
                seen = client.observe_terminal(sid, pid, digest, work, model, DENY)
                seen = {k: seen[k] for k in ("status", "outcome") if k in seen}
            except v2.V2Error as error:
                seen = {"status": "refused", "error": str(error)}
            cases[case] = {"message_types": [row["type"] for row in rows], "observer": seen,
                           "idle": [{"outcome": row.get("outcome"), "error": (row.get("error") or {}).get("type")}
                                    for row in rows if row["type"] == "idle"]}
        Provider.release.set()
        for case, (types, observer, error) in EXPECTED.items():
            seen = cases[case]
            if (seen["message_types"], seen["observer"], [row["error"] for row in seen["idle"]]) != (types, observer, [error]):
                raise SystemExit(f"unexpected {case} result: {json.dumps(seen)}")
        print(json.dumps({"schema": "opencode-v2-terminal-observer-probe/v1", "version": VERSION, "cases": cases}, indent=2))
    finally:
        Provider.release.set()
        if server:
            server.terminate()
            server.wait(timeout=5)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
