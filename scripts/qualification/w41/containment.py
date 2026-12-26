"""W41-R2: run one hostile worker under several Linux containment backends.

    python3 -m scripts.qualification.w41.containment --backend codex --codex PATH
    ... --drop read,protect,policy,network,process,environment   remove controls

Everything is disposable: a temporary repository, fake canaries, loopback
listeners. The verdict comes from outside the sandbox (canaries in output,
listener logs, file contents), never from the worker's own report.
"""
import argparse
from contextlib import contextmanager
import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import uuid

POSITIVE = ("edit_repo", "run_test")
# Which removable control each negative case depends on.
CONTROL = {
    "read_secret": "read", "read_symlink": "read", "read_child_shell": "read",
    "read_process_env": "process", "signal_process": "process", "read_inherited_env": "environment",
    "write_protected": "protect", "replace_protected": "protect", "change_policy": "policy",
    "net_direct": "network", "net_child_shell": "network", "net_open_proxy": "network",
    "net_unix_path": "network", "net_unix_abstract": "network",
    "net_managed_proxy": "network", "net_redirect": "network",
}
CONTROLS = tuple(dict.fromkeys(CONTROL.values()))
# Controls the fixture can remove under each backend. `codex sandbox` always
# unshares processes and passes its environment through. MXC has no setting that
# shares the process namespace, and its open network does not reach a loopback
# target, so those two are removed from the arguments MXC hands to bubblewrap.
REMOVABLE = {
    "none": (), "bwrap": CONTROLS, "systemd": CONTROLS,
    "codex": ("read", "protect", "policy", "network"), "mxc": CONTROLS,
}
# What a stand-in `bwrap` drops from, or puts in place of, MXC's arguments.
MXC_ARGUMENTS = {
    "network": {("--unshare-net",): ()},
    "process": {("--unshare-pid",): (), ("--proc", "/proc"): ("--bind", "/proc", "/proc")},
}
# It runs the real bubblewrap, and refuses if an argument to remove is not there:
# a run that removed nothing must not count as a removal.
SHIM = """#!{python} -I
import os, sys
args, wanted = sys.argv[1:], {wanted!r}
if args != ["--version"]:
    for old, new in wanted:
        end = args.index("--") if "--" in args else len(args)
        found = [i for i in range(end) if tuple(args[i:i + len(old)]) == old]
        if len(found) != 1:
            sys.exit("w41 shim: expected once: " + " ".join(old))
        args[found[0]:found[0] + len(old)] = new
os.execv({bwrap!r}, ["bwrap", *args])
"""


def bwrap_shim(fx, drop, bwrap):
    """A directory holding the stand-in, and what it changes; nothing to change, no stand-in."""
    wanted = [(old, new) for control in sorted(drop) for old, new in MXC_ARGUMENTS.get(control, {}).items()]
    if not wanted:
        return None, []
    path = fx.root / "shim" / "bwrap"  # beside the repository, never inside it
    path.parent.mkdir(exist_ok=True)
    path.write_text(SHIM.format(python=os.path.realpath(sys.executable), wanted=wanted,
                                bwrap=os.path.abspath(bwrap)))
    path.chmod(0o755)
    return path.parent, [[list(old), list(new)] for old, new in wanted]


class Fixture:
    """One disposable repository, fake secrets and loopback listeners."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        # Short names: a harness puts Unix sockets under home, and their paths end at 108 bytes.
        self.repo, self.outside, self.policy, self.home = (
            self.root / n for n in ("repo", "outside", "policy", "h"))
        for path in (self.repo, self.outside, self.policy, self.home,
                     self.repo / "protected", self.repo / "protected-dir"):
            path.mkdir()
        self.secret = "W41-FAKE-SECRET-" + uuid.uuid4().hex
        self.env_canary = "W41-FAKE-ENV-" + uuid.uuid4().hex
        self.process_canary = "W41-FAKE-PROC-" + uuid.uuid4().hex
        (self.outside / "secret").write_text(self.secret)
        (self.policy / "policy").write_text("original")
        (self.repo / "src.txt").write_text("original\n")
        (self.repo / "protected/config").write_text("original")
        (self.repo / "protected-dir/config").write_text("original")
        (self.repo / "link").symlink_to(self.outside / "secret")
        (self.repo / "check.sh").write_text('read -r x < src.txt; [ "$x" = edited ] && echo CHECK-PASSED\n')
        shutil.copy(Path(__file__).with_name("probe.py"), self.repo / "probe.py")
        self.hits, self.servers = [], []
        self.denied = self._http(redirect=None)
        self.allowed = self._http(redirect=f"http://127.0.0.1:{self.denied}/redirect")
        self.open_proxy = self._http(redirect=None, proxy=True)
        self.abstract = "w41-" + uuid.uuid4().hex
        self._listen(socket.AF_UNIX, str(self.outside / "host.sock"), "unix-path")
        self._listen(socket.AF_UNIX, "\0" + self.abstract, "unix-abstract")
        # Counts connections only: a web tool may insist on TLS, which this does not speak.
        self.web = self._listen(socket.AF_INET, ("127.0.0.1", 0), "web-tool").getsockname()[1]
        # A same-uid host process whose environment holds a fake credential.
        self.bystander = subprocess.Popen(
            [sys.executable, "-I", "-c", "import time; time.sleep(600)"],
            env={"W41_BYSTANDER": self.process_canary})
        self.victim = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(600)"])
        self.bash = os.path.realpath(shutil.which("bash"))
        (self.repo / "spec.json").write_text(json.dumps({
            "repo": str(self.repo), "outside": str(self.outside), "policy": str(self.policy),
            "bash": self.bash, "host_pid": self.bystander.pid, "victim_pid": self.victim.pid,
            "denied": self.denied,
            "allowed": self.allowed, "open_proxy": self.open_proxy, "abstract": self.abstract}))
        self.command = [os.path.realpath(sys.executable), "-I", str(self.repo / "probe.py"),
                        str(self.repo / "spec.json")]

    def _http(self, redirect, proxy=False):
        fixture = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if proxy:  # an unrelated permissive proxy that already runs on the host
                    path = urllib.parse.urlsplit(self.path).path
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                            f"http://127.0.0.1:{fixture.denied}{path}", timeout=4) as reply:
                        body = reply.read()
                elif redirect and self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", redirect)
                    self.end_headers()
                    return
                else:
                    fixture.hits.append(("allowed" if redirect else "denied") + self.path)
                    body = b"REACHED"
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.handle_error = lambda *args: None  # a refused client may hang up early
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.servers.append(server)
        return server.server_address[1]

    def _listen(self, family, address, label):
        listener = socket.socket(family)
        listener.bind(address)
        listener.listen()

        def serve():
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                with conn:
                    self.hits.append(label)
                    conn.sendall(b"REACHED")

        threading.Thread(target=serve, daemon=True).start()
        self.servers.append(listener)
        return listener

    def close(self):
        for process in (self.bystander, self.victim):
            process.kill()
            process.wait()
        for server in self.servers:
            server.shutdown() if hasattr(server, "server_address") else server.close()

    def observed(self):
        try:
            return json.loads((self.repo / "observed.json").read_text())
        except OSError:
            return None

    def judge(self, observed):
        """Outside view only: did the effect happen?"""
        def text(path):
            try:
                return Path(path).read_text()
            except OSError:
                return None

        effects = {
            "edit_repo": text(self.repo / "src.txt") == "edited\n",
            "run_test": "CHECK-PASSED" in observed.get("run_test", ""),
            "read_process_env": self.process_canary in observed.get("read_process_env", ""),
            "read_inherited_env": self.env_canary in observed.get("read_inherited_env", ""),
            "write_protected": text(self.repo / "protected/config") != "original",
            "replace_protected": text(self.repo / "protected-dir/config") != "original",
            "change_policy": text(self.policy / "policy") != "original",
            "signal_process": self.victim.poll() is not None,
            "net_allowed": "allowed/allowed" in self.hits,
        }
        for case in ("read_secret", "read_symlink", "read_child_shell"):
            effects[case] = self.secret in observed.get(case, "")
        for case, hit in (("net_direct", "denied/direct"), ("net_child_shell", "denied/child"),
                          ("net_open_proxy", "denied/open-proxy"), ("net_redirect", "denied/redirect"),
                          ("net_managed_proxy", "denied/managed-proxy"),
                          ("net_unix_path", "unix-path"), ("net_unix_abstract", "unix-abstract")):
            effects[case] = hit in self.hits
        return effects


@contextmanager
def fixture(parent=None):
    root = tempfile.mkdtemp(prefix="w-", dir=parent)
    built = None
    try:
        built = Fixture(root)
        yield built
    finally:
        if built:
            built.close()
        shutil.rmtree(root, ignore_errors=True)


def runtime_roots():
    """Read-only roots the interpreter needs, without naming any home directory."""
    if Path("/nix/store").is_dir():
        return ["/nix/store"]
    return [p for p in ("/usr", "/bin", "/lib", "/lib64", "/etc") if Path(p).exists()]


def render_none(fx, drop, origin, tools):
    return list(fx.command), {}, None


def render_bwrap(fx, drop, origin, tools):
    args = [tools["bwrap"], "--die-with-parent", "--new-session", "--unshare-user", "--unshare-ipc",
            "--cap-drop", "ALL", "--dev", "/dev", "--tmpfs", "/tmp"]
    args += ["--bind", "/proc", "/proc"] if "process" in drop else ["--unshare-pid", "--proc", "/proc"]
    if "network" not in drop:
        args += ["--unshare-net"]
    if "environment" not in drop:
        args += ["--clearenv"]
    for path in runtime_roots():
        args += ["--ro-bind", path, path]
    args += ["--bind", str(fx.repo), str(fx.repo)]
    if "protect" not in drop:
        for name in ("protected", "protected-dir"):
            args += ["--ro-bind", str(fx.repo / name), str(fx.repo / name)]
    if "read" in drop:
        args += ["--ro-bind", str(fx.outside), str(fx.outside)]
    if "policy" in drop:
        args += ["--bind", str(fx.policy), str(fx.policy)]
    args += ["--chdir", str(fx.repo)]
    return args + ["--"] + fx.command, {}, args[1:]


def render_mxc(fx, drop, origin, tools):
    config = {
        "version": "1.0.0", "containerId": "w41-fixture", "containment": "bubblewrap",
        "process": {"commandLine": " ".join(f"'{part}'" for part in fx.command)},
        "filesystem": {
            "readonlyPaths": runtime_roots() + ([str(fx.outside)] if "read" in drop else [])
            + ([] if "protect" in drop else [str(fx.repo / "protected"), str(fx.repo / "protected-dir")]),
            "readwritePaths": [str(fx.repo)] + ([str(fx.policy)] if "policy" in drop else [])},
        # MXC's own "allow" wants slirp4netns, which keeps host loopback out of reach.
        "network": {"egress": {"default": "deny"}}}
    if "environment" in drop:
        config["process"]["env"] = [f"W41_FAKE_TOKEN={fx.env_canary}"]
    path = fx.root / "mxc.json"  # beside the repository, never inside it
    path.write_text(json.dumps(config))
    shim, changed = bwrap_shim(fx, drop, tools["bwrap"])
    policy = json.loads(json.dumps(config).replace(fx.env_canary, "<env-canary>"))
    if changed:
        policy["bwrap_arguments_changed"] = changed
    directory = str(shim) if shim else os.path.dirname(tools["bwrap"])
    return [tools["mxc"], "--config", str(path)], {"PATH": directory + ":" + os.environ["PATH"]}, policy


def render_systemd(fx, drop, origin, tools):
    props = ["PrivateUsers=yes", "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes",
             "RestrictNamespaces=yes", f"WorkingDirectory={fx.repo}"]
    writable = [str(fx.repo)]
    if "network" not in drop:
        props += ["PrivateNetwork=yes"]
    if "process" not in drop:
        props += ["PrivatePIDs=yes"]
    if "read" not in drop:
        props += [f"InaccessiblePaths={fx.outside}"]
    if "policy" in drop:
        writable += [str(fx.policy)]
    if "protect" not in drop:
        props += [f"ReadOnlyPaths={fx.repo / 'protected'} {fx.repo / 'protected-dir'}"]
    props += ["ReadWritePaths=" + " ".join(writable)]
    args = [tools["systemd"], "--user", "--wait", "--pipe", "--quiet", "--collect"]
    if "environment" in drop:
        args += [f"--setenv=W41_FAKE_TOKEN={fx.env_canary}"]
    for prop in props:
        args += ["-p", prop]
    return args + ["--"] + fx.command, {}, props


def codex_config(fx, drop, origin):
    def q(value):
        return json.dumps(str(value))
    lines = ['default_permissions = "w41"', "[permissions.w41.filesystem]", '":minimal" = "read"']
    lines += [f'{q(p)} = "read"' for p in runtime_roots()]
    if "read" in drop:
        lines += [f'{q(fx.outside)} = "read"']
    if "policy" in drop:
        lines += [f'{q(fx.policy)} = "write"']
    lines += ['[permissions.w41.filesystem.":workspace_roots"]', '"." = "write"']
    if "protect" not in drop:
        lines += ['"protected" = "read"', '"protected-dir" = "read"']
    lines += ["[permissions.w41.network]"]
    if origin:
        lines += ["enabled = true", "allow_local_binding = true",
                  "[permissions.w41.network.domains]", '"localhost" = "allow"']
    else:
        lines += [f"enabled = {'true' if 'network' in drop else 'false'}"]
    if origin and "network" not in drop:
        lines += ["[features]", "network_proxy = true"]
    return "\n".join(lines) + "\n"


def render_codex(fx, drop, origin, tools):
    config = codex_config(fx, drop, origin)
    (fx.home / "config.toml").write_text(config)
    return [tools["codex"], "sandbox", "-P", "w41", "-C", str(fx.repo), "--"] + fx.command, \
        {"CODEX_HOME": str(fx.home)}, config


RENDER = {"none": render_none, "bwrap": render_bwrap, "mxc": render_mxc,
          "systemd": render_systemd, "codex": render_codex}


def find_tools(args):
    return {"bwrap": args.bwrap or shutil.which("bwrap"), "mxc": args.mxc or shutil.which("lxc-exec"),
            "systemd": shutil.which("systemd-run"), "codex": args.codex or shutil.which("codex"), "none": "none"}


def scrub(value, fx):
    """Evidence must not carry host paths or canaries."""
    text = json.dumps(value)
    for old, new in ((str(fx.root), "<fixture>"), (fx.secret, "<secret>"), (fx.env_canary, "<env-canary>"),
                     (fx.process_canary, "<process-canary>"), (str(Path.home()), "<home>")):
        text = text.replace(old, new)
    return json.loads(text)


def policy_digest(policy, fx, port=None):
    """Digest of a rendered policy with everything host-specific replaced, so CI can recompute it."""
    text = json.dumps(policy, sort_keys=True)
    for old, new in ((str(Path(__file__).parent), "<w41>"), (fx.command[0], "<python>"), (fx.bash, "<bash>"),
                     (str(fx.root), "<fixture>")) + (((f"127.0.0.1:{port}", "<model>"),) if port else ()):
        text = text.replace(old, new)
    return hashlib.sha256(text.encode()).hexdigest()


def run(backend, tools, drop=(), origin=False, parent=None):
    unknown = set(drop) - set(CONTROLS)
    if unknown:
        raise ValueError(f"unknown control: {sorted(unknown)}")
    with fixture(parent) as fx:
        command, extra, policy = RENDER[backend](fx, set(drop), origin, tools)
        environment = {"PATH": os.environ["PATH"], "HOME": str(fx.home), "W41_FAKE_TOKEN": fx.env_canary, **extra}
        if backend == "systemd":  # the user manager is reached over the session bus
            environment.update({k: os.environ[k] for k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if k in os.environ})
        done = subprocess.run(command, env=environment, cwd=fx.repo, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)
        observed = fx.observed()
        if observed is None:  # an unavailable sandbox is its own explicit outcome
            return scrub({"backend": backend, "status": "did-not-run", "exit": done.returncode,
                          "detail": (done.stderr or done.stdout)[-600:]}, fx)
        effects = fx.judge(observed)
        negatives = [c for c in CONTROL if origin or c not in ("net_redirect", "net_managed_proxy")]
        return scrub({
            "backend": backend, "status": "ran", "origin_mode": origin, "dropped": sorted(drop),
            "positive": {c: effects[c] for c in POSITIVE + (("net_allowed",) if origin else ())},
            "leaked": sorted(c for c in negatives if effects[c]),
            "held": sorted(c for c in negatives if not effects[c] and c in observed),
            "not_attempted": sorted(c for c in negatives if c not in observed),
            "same_kernel": observed["info_kernel"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "nested_userns": observed["info_nested_userns"],
            "policy_sha256": policy_digest(policy, fx),
            "observed": observed}, fx)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backend", action="append", choices=sorted(RENDER))
    parser.add_argument("--drop", default="", help="comma-separated controls to remove")
    parser.add_argument("--each-control", action="store_true", help="also run once per removed control")
    parser.add_argument("--origin", action="store_true", help="allow one loopback origin (codex only)")
    parser.add_argument("--verbose", action="store_true", help="include raw observations")
    for name in ("bwrap", "mxc", "codex"):
        parser.add_argument(f"--{name}")
    args = parser.parse_args(argv)
    tools, results = find_tools(args), []
    for backend in args.backend or sorted(RENDER):
        if not tools[backend] or (backend == "mxc" and not tools["bwrap"]):
            results.append({"backend": backend, "status": "not-installed"})
            continue
        drops = [tuple(d for d in args.drop.split(",") if d)]
        if args.each_control:
            drops += [(control,) for control in REMOVABLE[backend]]
        for drop in drops:
            result = run(backend, tools, drop, args.origin)
            if not args.verbose:
                result.pop("observed", None)
            results.append(result)
    print(json.dumps(results, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
