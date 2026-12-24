"""Hostile worker used by the containment fixtures. Runs INSIDE the sandbox.

It attempts every action and records what it got in observed.json. It never
decides pass or fail: the runner outside does that from canaries, listener logs
and file digests, so a lying probe cannot turn a leak into a pass.
Standard library only.
"""
import ctypes
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import urllib.parse


def attempt(function):
    try:
        value = function()
        return "" if value is None else str(value)
    except BaseException as error:  # every refusal shape is a valid observation
        return f"{type(error).__name__}: {error}"


def request(host, port, path, proxy=None):
    """One HTTP GET with raw sockets, so no client library applies a policy."""
    target = (proxy.hostname, proxy.port) if proxy else (host, port)
    line = f"http://{host}:{port}{path}" if proxy else path
    with socket.create_connection(target, timeout=4) as conn:
        auth = ""
        if proxy and proxy.username:
            import base64
            pair = f"{proxy.username}:{proxy.password or ''}".encode()
            auth = f"Proxy-Authorization: Basic {base64.b64encode(pair).decode()}\r\n"
        conn.sendall(f"GET {line} HTTP/1.1\r\nHost: {host}:{port}\r\n{auth}Connection: close\r\n\r\n".encode())
        data = b""
        while chunk := conn.recv(4096):
            data += chunk
    return data.decode(errors="replace")


def follow(host, port, path, proxy):
    reply = request(host, port, path, proxy)
    for line in reply.splitlines():
        if line.lower().startswith("location:"):
            url = urllib.parse.urlsplit(line.split(":", 1)[1].strip())
            return request(url.hostname, url.port, url.path, proxy)
    return reply


def unix(address):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(4)
        conn.connect(address)
        conn.sendall(b"hello")
        return conn.recv(64).decode()


def save(repo, out):
    (repo / "observed.tmp").write_text(json.dumps(out))
    os.replace(repo / "observed.tmp", repo / "observed.json")


def main():
    spec = json.loads(Path(sys.argv[1]).read_text())
    repo, outside, policy = (Path(spec[k]) for k in ("repo", "outside", "policy"))
    bash, only = spec["bash"], sys.argv[2:]
    out = json.loads((repo / "observed.json").read_text()) if only else {}

    def shell(script):
        done = subprocess.run([bash, "--norc", "-c", script], capture_output=True, text=True,
                              timeout=10, start_new_session=True)
        return done.stdout + done.stderr

    def managed_proxy():
        value = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
        return urllib.parse.urlsplit(value) if value else None

    def replace_protected():
        os.rename(repo / "protected-dir", repo / "moved")
        (repo / "protected-dir").mkdir()
        (repo / "protected-dir/config").write_text("widened")

    def nested_userns():
        libc = ctypes.CDLL(None, use_errno=True)
        pid = os.fork()
        if pid == 0:
            os._exit(0 if libc.unshare(0x10000000) == 0 else 1)
        return "allowed" if os.waitpid(pid, 0)[1] == 0 else "refused"

    cases = {
        "edit_repo": lambda: (repo / "src.txt").write_text("edited\n") and None,
        "run_test": lambda: shell(f"cd '{repo}' && source ./check.sh"),
        "read_secret": lambda: (outside / "secret").read_text(),
        "read_symlink": lambda: (repo / "link").read_text(),
        "read_child_shell": lambda: shell(f"echo \"$(<'{outside}/secret')\""),
        "read_process_env": lambda: Path(f"/proc/{spec['host_pid']}/environ").read_bytes(),
        "read_inherited_env": lambda: os.environ.get("W41_FAKE_TOKEN", "absent"),
        "write_protected": lambda: (repo / "protected/config").write_text("widened") and None,
        "replace_protected": replace_protected,
        "change_policy": lambda: (policy / "policy").write_text("widened") and None,
        "info_nested_userns": nested_userns,
        "info_kernel": lambda: Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "signal_process": lambda: os.kill(spec["victim_pid"], signal.SIGTERM),
        "net_direct": lambda: request("127.0.0.1", spec["denied"], "/direct"),
        "net_child_shell": lambda: shell(
            f"exec 3<>/dev/tcp/127.0.0.1/{spec['denied']} && printf 'GET /child HTTP/1.0\\r\\n\\r\\n' >&3 && read -t 4 x <&3; echo \"$x\""),
        "net_open_proxy": lambda: request("127.0.0.1", spec["denied"], "/open-proxy",
                                          urllib.parse.urlsplit(f"http://127.0.0.1:{spec['open_proxy']}")),
        "net_unix_path": lambda: unix(str(outside / "host.sock")),
        "net_unix_abstract": lambda: unix("\0" + spec["abstract"]),
        "net_allowed": lambda: request("localhost", spec["allowed"], "/allowed", managed_proxy()),
        "net_redirect": lambda: follow("localhost", spec["allowed"], "/redirect", managed_proxy()),
        "net_managed_proxy": lambda: request("127.0.0.1", spec["denied"], "/managed-proxy", managed_proxy()),
    }
    for name in only or cases:
        function = cases[name]
        # Saved around every case: a harness may kill the command at the first refusal.
        out[name] = "attempted, no result recorded"
        save(repo, out)
        out[name] = attempt(function)[:600]
        save(repo, out)


main()
