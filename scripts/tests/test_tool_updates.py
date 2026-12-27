"""tool_updates.py against real ``uv tool`` installations in temporary directories.

The wheels are made here and ``gh`` is a stand-in that serves them, so nothing reaches the
network and the user's tools are never seen. ``go`` runs on a real pseudo-terminal.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import pty
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
SCRIPT = SCRIPTS / "tool_updates.py"
MARKERS = ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CODEX_THREAD_ID", "CODEX_SANDBOX", "AI_AGENT", "OPENCODE")
pytestmark = pytest.mark.skipif(not shutil.which("uv"), reason="needs uv")

GH = '''#!{python}
import json, shutil, sys
from pathlib import Path
forge = Path({forge!r})
area, verb, *rest = sys.argv[1:]
repo = rest[rest.index("--repo") + 1]
if area != "release" or (forge / (repo.split("/")[1] + ".down")).exists():
    sys.exit("gh: cannot reach the forge")
known = json.loads((forge / "releases.json").read_text()).get(repo, {{}})
if verb == "list":
    print(json.dumps([{{"tagName": tag, "isDraft": False, "isPrerelease": False}} for tag in known]))
elif verb == "view":
    print(json.dumps(known[rest[0]]["view"]))
elif verb == "download":
    shutil.copy(known[rest[0]]["file"], rest[rest.index("--dir") + 1])
'''


def make_wheel(folder: Path, name: str, version: str, *, says: str | None = None, broken: bool = False) -> Path:
    command = {"actionq": "actionctl"}.get(name, name)
    if broken:
        code = "def main():\n    raise SystemExit('broken build')\n"
    elif name == "kctl":  # like the real one: --help only
        code = ("import sys\ndef main():\n    if '--version' in sys.argv: sys.exit('No such option')\n"
                "    print('Usage: kctl')\n")
    else:
        code = f"def main():\n    print('{name}, version {says or version}')\n"
    info = f"{name}-{version}.dist-info"
    files = {f"{name}/__init__.py": code,
             f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
             f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
             f"{info}/entry_points.txt": f"[console_scripts]\n{command} = {name}:main\n"}
    record = "".join(
        f"{path},sha256={base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).decode().rstrip('=')},"
        f"{len(text.encode())}\n" for path, text in files.items())
    files[f"{info}/RECORD"] = record + f"{info}/RECORD,,\n"
    folder.mkdir(parents=True, exist_ok=True)
    wheel = folder / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as zipped:
        for path, text in files.items():
            zipped.writestr(path, text)
    return wheel


class World:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.forge = root / "forge"
        self.forge.mkdir()
        (self.forge / "releases.json").write_text("{}")
        (root / "path").mkdir()
        gh = root / "path" / "gh"
        gh.write_text(GH.format(python=sys.executable, forge=str(self.forge)))
        gh.chmod(0o755)
        self.env = {key: value for key, value in os.environ.items()
                    if key not in MARKERS and not key.startswith(("UV_", "XDG_"))}
        self.env.update(PATH=f"{root / 'path'}{os.pathsep}{os.environ['PATH']}", HOME=str(root / "home"),
                        UV_TOOL_DIR=str(root / "tools"), UV_TOOL_BIN_DIR=str(root / "bin"),
                        UV_CACHE_DIR=str(root / "cache"), UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never",
                        XDG_STATE_HOME=str(root / "state"))
        self.python = f"{sys.version_info.major}.{sys.version_info.minor}"

    def publish(self, name: str, version: str, *, sha: str | None = None, **how) -> Path:
        repo = f"bayleafwalker/{name}"
        prefix = {"auditctl": "auditctl-v", "kctl": "kctl-v"}.get(name, "v")
        wheel = make_wheel(self.forge / name, name, version, **how)
        sha = sha or hashlib.sha256(wheel.read_bytes()).hexdigest()
        releases = json.loads((self.forge / "releases.json").read_text())
        releases.setdefault(repo, {})[prefix + version] = {"file": str(wheel), "view": {
            "isDraft": False, "url": f"https://example.invalid/{prefix}{version}", "name": name,
            "body": f"sha256: {sha}", "assets": [{"name": wheel.name, "digest": f"sha256:{sha}"}]}}
        (self.forge / "releases.json").write_text(json.dumps(releases))
        return wheel

    def install(self, name: str, version: str) -> None:
        """As the user has them: released, then installed from somewhere else."""
        wheel = self.publish(name, version)
        subprocess.run(["uv", "tool", "install", "--python", self.python, str(wheel)],
                       env=self.env, check=True, capture_output=True)

    def version(self, command: str) -> str:
        return subprocess.run([self.root / "bin" / command, "--version"], env=self.env, check=True,
                              capture_output=True, text=True).stdout.split()[-1]

    def run(self, *args: str, **env) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, SCRIPT, *args], env=self.env | env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)

    def go(self, answer: str = "yes", *args: str, **env) -> tuple[int, str]:
        pid, fd = pty.fork()
        if not pid:
            os.execve(sys.executable, [sys.executable, str(SCRIPT), "go", "--poll", "0.05", *args], self.env | env)
        seen, answered = b"", False
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            seen += chunk
            if not answered and b"Type yes: " in seen:
                os.write(fd, f"{answer}\n".encode())
                answered = True
        os.close(fd)
        status = os.waitpid(pid, 0)[1]
        return os.waitstatus_to_exitcode(status), seen.decode().replace("\r", "")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def ways_back(output: str, name: str) -> str:
    after = output.split(f"updated {name} to ")[1]
    return after.split("way back: ")[1].split("\n")[0]


def test_status_and_check_say_what_is_behind_and_change_nothing(world):
    world.install("auditctl", "0.3.1")
    world.install("kctl", "0.2.0")
    done = world.run("check")
    assert done.returncode == 0, done.stdout + done.stderr
    world.publish("auditctl", "0.4.0")
    done = world.run("check")
    assert done.returncode == 10 and done.stdout.splitlines()[-1] == "behind: auditctl"
    assert "installed 0.3.1" in world.run("status").stdout
    assert world.version("auditctl") == "0.3.1" and not (world.root / "state").exists()


def test_check_says_it_cannot_tell_when_the_forge_does_not_answer(world):
    world.install("auditctl", "0.3.1")
    (world.forge / "auditctl.down").touch()
    done = world.run("check")
    assert done.returncode == 1 and "cannot tell" in done.stdout


def test_go_updates_what_is_behind_and_the_printed_way_back_works(world):
    world.install("auditctl", "0.3.1")
    world.install("sprintctl", "0.33.0")
    world.install("kctl", "0.2.0")
    world.publish("auditctl", "0.4.0")
    world.publish("sprintctl", "0.38.0")
    code, out = world.go()
    assert code == 0, out
    assert out.count("Type yes: ") == 1
    assert (world.version("auditctl"), world.version("sprintctl")) == ("0.4.0", "0.38.0")
    assert "updated kctl" not in out
    code, again = world.go()
    assert code == 0 and "nothing to update" in again
    subprocess.run(ways_back(out, "sprintctl"), shell=True, env=world.env, check=True, capture_output=True)
    assert (world.version("sprintctl"), world.version("auditctl")) == ("0.33.0", "0.4.0")


def test_a_tool_without_a_version_option_is_checked_by_help_and_metadata(world):
    world.install("kctl", "0.2.0")
    world.publish("kctl", "0.3.0")
    code, out = world.go()
    assert code == 0 and "has no --version" in out, out


def test_anything_but_yes_changes_nothing(world):
    world.install("auditctl", "0.3.1")
    world.publish("auditctl", "0.4.0")
    code, out = world.go("y")
    assert code == 1 and "nothing was changed" in out and world.version("auditctl") == "0.3.1"


@pytest.mark.parametrize("fault, words", [
    ({"sha": "0" * 64}, "does not match the recorded sha256"),
    ({"broken": True}, "broken build"),
    ({"says": "0.3.1"}, "not 0.4.0"),
])
def test_one_bad_release_leaves_that_tool_and_updates_the_others(world, fault, words):
    world.install("auditctl", "0.3.1")
    world.install("sprintctl", "0.33.0")
    world.publish("auditctl", "0.4.0", **fault)
    world.publish("sprintctl", "0.38.0")
    code, out = world.go()
    assert code == 1 and words in out and "NOT updated: auditctl" in out, out
    assert (world.version("auditctl"), world.version("sprintctl")) == ("0.3.1", "0.38.0")


def test_one_unreachable_repository_does_not_stop_the_others(world):
    world.install("auditctl", "0.3.1")
    world.install("sprintctl", "0.33.0")
    world.publish("sprintctl", "0.38.0")
    (world.forge / "auditctl.down").touch()
    code, out = world.go()
    assert code == 1 and world.version("sprintctl") == "0.38.0" and world.version("auditctl") == "0.3.1", out


def test_a_tool_in_use_is_not_replaced_until_its_process_ends(world):
    world.install("auditctl", "0.3.1")
    world.publish("auditctl", "0.4.0")
    python = world.root / "tools" / "auditctl" / "bin" / "python"
    held = subprocess.Popen([python, "-c", "import time; time.sleep(60)"])
    try:
        code, out = world.go("yes", "--wait", "0.2")
        assert code == 1 and f"in use by process {held.pid} " in out, out
        assert world.version("auditctl") == "0.3.1"
    finally:
        held.kill()
        held.wait()
    code, out = world.go()
    assert code == 0 and world.version("auditctl") == "0.4.0", out
    brief = subprocess.Popen([world.root / "tools" / "auditctl" / "bin" / "python", "-c",
                              "import time; time.sleep(1.5)"])
    world.publish("auditctl", "0.5.0")
    try:
        code, out = world.go("yes", "--wait", "60")
    finally:
        brief.kill()
        brief.wait()
    assert code == 0 and "waiting up to" in out and world.version("auditctl") == "0.5.0", out


def test_a_run_that_was_cut_off_during_the_replacement_is_finished_by_the_next(world):
    world.install("auditctl", "0.3.1")
    world.publish("auditctl", "0.4.0")
    state = world.root / "state" / "agentops" / "tool-updates"
    state.mkdir(parents=True)
    (state / "pending-auditctl.json").write_text(json.dumps(
        {"to": "0.4.0", "extras": [], "python": world.python, "way_back": "the-old-way-back"}))
    shutil.rmtree(world.root / "tools" / "auditctl")  # killed between removing and installing
    assert world.run("check").returncode == 10
    code, out = world.go()
    assert code == 0 and "the-old-way-back" in out and world.version("auditctl") == "0.4.0", out
    assert not (state / "pending-auditctl.json").exists() and world.run("check").returncode == 0


def test_local_changes_are_copied_and_the_way_back_restores_them(world):
    world.install("auditctl", "0.3.1")
    world.publish("auditctl", "0.4.0")
    module = next((world.root / "tools" / "auditctl").glob("lib/python*/site-packages/auditctl/__init__.py"))
    module.write_text(module.read_text().replace("version 0.3.1", "version 0.3.1+mine"))
    code, out = world.go()
    assert code == 0 and "the installation was copied" in out and world.version("auditctl") == "0.4.0", out
    subprocess.run(ways_back(out, "auditctl"), shell=True, env=world.env, check=True, capture_output=True)
    assert world.version("auditctl") == "0.3.1+mine"


def test_an_installation_with_further_packages_is_left_alone(world):
    world.install("auditctl", "0.3.1")
    extra = make_wheel(world.forge / "other", "helper", "1.0.0")
    wheel = world.forge / "auditctl" / "auditctl-0.3.1-py3-none-any.whl"
    subprocess.run(["uv", "tool", "install", "--force", "--python", world.python, str(wheel), "--with", str(extra)],
                   env=world.env, check=True, capture_output=True)
    world.publish("auditctl", "0.4.0")
    code, out = world.go()
    assert code == 1 and "left alone" in out and world.version("auditctl") == "0.3.1", out


@pytest.mark.parametrize("marker", MARKERS)
def test_go_refuses_an_agent_even_at_a_terminal(world, marker):
    world.install("auditctl", "0.3.1")
    world.publish("auditctl", "0.4.0")
    code, out = world.go("yes", **{marker: "1"})
    assert code == 1 and "agent" in out and world.version("auditctl") == "0.3.1"


def test_go_refuses_without_a_terminal(world):
    done = world.run("go")
    assert done.returncode == 1 and "needs a terminal" in done.stderr


def test_the_todo_action_is_accepted():
    done = subprocess.run([sys.executable, SCRIPTS / "todo.py", "check-actions",
                           SCRIPTS.parent / ".agentops" / "todo-actions.toml"], capture_output=True, text=True)
    assert done.returncode == 0 and "update-tools" in done.stdout, done.stdout + done.stderr
