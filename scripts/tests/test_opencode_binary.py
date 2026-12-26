"""Which OpenCode is started when a wrapper may be installed under the usual name."""
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import workbench as wb  # noqa: E402
import workbench_day  # noqa: E402

# PATH layout, as the names in each directory in order, and the one that must start.
LAYOUTS = {
    "shim-first": ([("opencode",), ("opencode", "opencode-unsandboxed")], (0, "opencode")),
    "both": ([("opencode", "opencode-unsandboxed")], (0, "opencode-unsandboxed")),
    "usual-only": ([("opencode",)], (0, "opencode")),
    "second-earlier-alone": ([("opencode-unsandboxed",), ("opencode",)], (1, "opencode")),
}


def install(tmp_path, monkeypatch, layout):
    dirs = []
    for index, names in enumerate(layout):
        bin_dir = tmp_path / f"bin{index}"
        bin_dir.mkdir()
        dirs.append(bin_dir)
        for name in names:
            exe = bin_dir / name
            exe.write_text("#!/bin/sh\nif [ \"$2\" = --help ]; then echo 'run --model --format'; exit 0; fi\n"
                           f"echo bin{index}/{name} >> {tmp_path}/started\n")
            exe.chmod(0o755)
    tools = tmp_path / "tools"  # git only, so that nothing the host has installed is found
    tools.mkdir()
    (tools / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, [*dirs, tools])))


@pytest.fixture(params=list(LAYOUTS))
def installed(request, tmp_path, monkeypatch):
    layout, (index, name) = LAYOUTS[request.param]
    install(tmp_path, monkeypatch, layout)
    return tmp_path / f"bin{index}" / name


def dispatch(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=tree, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "commit", "--allow-empty", "-qm", "base"], cwd=tree, check=True)
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "dispatch_run.py"), "--worker", "opencode", "--model", "provider/model",
         "--data-boundary-attested", "--worktree", str(tree), "--status-file", str(tmp_path / "status.json"),
         "prompt"], capture_output=True, text=True)


def test_dispatch_run(installed, tmp_path):
    result = dispatch(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "started").read_text().split() == [f"{installed.parent.name}/{installed.name}"]
    assert json.loads((tmp_path / "status.json").read_text())["worker"] == "opencode"


@pytest.mark.parametrize("layout", [[()], [("opencode-unsandboxed",)]], ids=["neither", "second-only"])
def test_without_the_usual_name_dispatch_run_fails_as_before(tmp_path, monkeypatch, layout):
    install(tmp_path, monkeypatch, layout)
    result = dispatch(tmp_path)
    assert result.returncode == 2
    assert "opencode CLI not found on PATH" in result.stderr
    assert not (tmp_path / "started").exists()


def test_resumed_workbench_session_starts_the_original(installed):
    thread = wb.Thread(tool="opencode", id="ses_1", folder="/tmp", title="t", updated=0.0)
    command = wb.resume_command(thread)
    assert shutil.which(command[0]) == str(installed)
    assert command[1:] == ["--session", "ses_1"]
    assert thread.key == "opencode:ses_1"


def test_new_workbench_session_starts_the_usual_name(installed, tmp_path):
    started = []

    class Day:
        env = dict(os.environ)

        def ask(self, *a, **k):
            return "opencode"

        def start(self, command):
            started.append(command)
            return True

    assert workbench_day.Day.new(Day(), str(tmp_path), "opencode") == 0
    assert started == [["kitty", "--directory", str(tmp_path), "opencode"]]


@pytest.mark.parametrize("names,expected", [
    (("opencode", "opencode-unsandboxed"), "opencode-unsandboxed"),
    (("opencode",), "opencode"),
])
def test_inbox_unit_starts_the_original(tmp_path, names, expected):
    unit = (SCRIPTS.parent / "ops" / "systemd" / "opencode-serve-inbox.service").read_text()
    [line] = [line for line in unit.splitlines() if line.startswith("ExecStart=")]
    for name in names:
        exe = tmp_path / name
        exe.write_text(f"#!/bin/sh\necho {name} \"$@\"\n")
        exe.chmod(0o755)
    shell, flag, script = shlex.split(line.removeprefix("ExecStart="))
    script = script.replace("$$", "$").replace("/run/current-system/sw/bin", str(tmp_path))
    result = subprocess.run([shell, flag, script], capture_output=True, text=True, check=True)
    assert result.stdout.split() == [expected, "serve", "--hostname", "127.0.0.1", "--port", "4096"]
