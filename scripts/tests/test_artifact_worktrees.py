"""`agentops artifacts report --worktrees` and `retire --worktrees LIST` on throwaway repositories.

Every test has a bare "server" and a clone `dev/demo` with worktrees under `dev/demo.worktrees/`.
Processes, sessions and pull requests are passed in, so the machine running the tests does not
matter; `process_uses` itself is tested against this process and against a made-up /proc.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1]
sys.path.insert(0, str(SCRIPTS))
import artifact_worktrees as wt  # noqa: E402
import artifacts  # noqa: E402

PYC_BYTES = b"\xf3\r\r\n" + b"\0" * 12
LATER = 30 * 86400  # the checks run as if a month had passed since the worktrees were made


def git(where: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(where), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                           "-c", "protocol.file.allow=always", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class Dev:
    def __init__(self, base: Path):
        self.base, self.dev, self.root = base, base / "dev", base / "dev" / "_artifacts"
        self.root.mkdir(parents=True)
        self.repo = self.clone("demo")
        self.uses = wt.Uses()
        self.pulls: dict = {}
        self.age = LATER

    def clone(self, name: str) -> Path:
        server, seed, repo = self.base / f"{name}.git", self.base / f"{name}-seed", self.dev / name
        git(self.base, "init", "-q", "--bare", "-b", "main", str(server))
        git(self.base, "init", "-q", "-b", "main", str(seed))
        (seed / ".gitignore").write_text("ignored/\n__pycache__/\n.venv/\n.env\n*.db\nnode_modules/\nresult\n"
                                         ".mypy_cache/\nobj/\n.pytest_cache/\n.ruff_cache/\n")
        (seed / "code.py").write_text("print('hello')\n")
        git(seed, "add", ".")
        git(seed, "commit", "-qm", "init")
        git(seed, "push", "-q", str(server), "main")
        git(self.base, "clone", "-q", str(server), str(repo))
        return repo

    def add(self, name: str, *args: str, repo: Path | None = None) -> Path:
        repo = repo or self.repo
        path = self.dev / f"{repo.name}.worktrees" / name
        git(repo, "worktree", "add", "-q", *(args or ("-b", name)), str(path), "origin/main")
        return path

    def survey(self, **options) -> wt.Survey:
        options = {"now": time.time() + self.age, "processes": lambda: self.uses, "sessions": lambda since: wt.Uses(),
                   "pulls": lambda repo: self.pulls, "network_seconds": 20, **options}
        if "address" in wt.Survey.__init__.__annotations__:  # these servers are folders
            options.setdefault("address", lambda configured, used: None)
        return wt.Survey(artifacts.repos(self.dev), **options)

    def judge(self) -> dict[str, wt.Row]:
        return {Path(row.path).name: row for row in self.survey().scan()[0]}

    def codes(self, name: str) -> tuple[str, set[str]]:
        row = self.judge()[name]
        return row.state, {r["code"] for r in row.keep + row.unknown}


@pytest.fixture
def dev(tmp_path: Path) -> Dev:
    return Dev(tmp_path)


@pytest.fixture
def cli(dev: Dev, monkeypatch, capsys):
    """The command itself, with the machine's processes and sessions replaced."""
    def survey(root, idle_days, only=None):
        look = dev.survey(idle_days=idle_days)
        look.repos = [r for r in look.repos if not only or r.name in only]
        return look
    monkeypatch.setattr(artifacts, "survey", survey)

    def run(*args: str) -> tuple[int, str, str]:
        code = artifacts.main(["--root", str(dev.root), *args])
        out = capsys.readouterr()
        return code, out.out, out.err
    return run


def commit(path: Path, name: str = "work.txt") -> str:
    (path / name).write_text(name)
    git(path, "add", name)
    git(path, "commit", "-qm", name)
    return git(path, "rev-parse", "HEAD")


# ------------------------------------------------------------------------- judging

def test_a_clean_merged_worktree_is_removable_and_the_scan_changes_nothing(dev: Dev):
    path = dev.add("done")
    (path / "__pycache__").mkdir()
    (path / "__pycache__" / "credentials.cpython-313.pyc").write_bytes(PYC_BYTES)
    refs = git(dev.repo, "for-each-ref")
    index = (dev.repo / ".git/worktrees/done/index").stat().st_mtime_ns
    row = dev.judge()["done"]
    assert (row.state, row.branch, row.drops) == ("removable", "done", ["__pycache__"])
    assert git(dev.repo, "for-each-ref") == refs
    assert (dev.repo / ".git/worktrees/done/index").stat().st_mtime_ns == index
    assert not (dev.repo / ".git/FETCH_HEAD").exists()


def test_a_detached_worktree_in_main_is_removable(dev: Dev):
    dev.add("loose", "--detach")
    row = dev.judge()["loose"]
    assert (row.state, row.branch) == ("removable", None)


def test_main_is_read_from_the_server_not_from_the_last_fetch(dev: Dev):
    path = dev.add("landed")
    commit(path)
    git(path, "push", "-q", str(dev.base / "demo.git"), "HEAD:main")  # origin/main here stays old
    before = git(dev.repo, "rev-parse", "origin/main")
    assert dev.codes("landed") == ("removable", set())
    assert git(dev.repo, "rev-parse", "origin/main") == before
    git(dev.base / "demo-seed", "push", "-qf", str(dev.base / "demo.git"), "main")  # taken out again
    assert dev.codes("landed") == ("keep", {"unmerged"})


@pytest.mark.parametrize("name, spoil, code", [
    ("changed", lambda d, p: (p / "code.py").write_text("changed"), "changed"),
    ("staged", lambda d, p: ((p / "code.py").write_text("x"), git(p, "add", ".")), "changed"),
    ("new", lambda d, p: (p / "note.txt").write_text("x"), "new-files"),
    ("ignored", lambda d, p: ((p / "ignored").mkdir(), (p / "ignored/run.txt").write_text("x")), "ignored-files"),
    ("env", lambda d, p: (p / ".env").write_text("TOKEN=hunter2"), "ignored-files"),
    ("database", lambda d, p: (p / "app.db").write_text("x"), "ignored-files"),
    ("locked", lambda d, p: git(d.repo, "worktree", "lock", str(p)), "locked"),
    ("index-lock", lambda d, p: (d.repo / ".git/worktrees/index-lock/index.lock").touch(), "locked"),
    ("missing", lambda d, p: shutil.rmtree(p), "folder-missing"),
    ("local-commit", lambda d, p: commit(p), "unmerged"),
    ("nested-repo", lambda d, p: git(d.base, "init", "-q", str(p / "inner")), "new-files"),
    ("bisect", lambda d, p: git(p, "bisect", "start"), "git-state"),
    ("assumed", lambda d, p: ((p / "code.py").write_text("x"),
                              git(p, "update-index", "--assume-unchanged", "code.py")), "hidden-changes"),
    ("skipped", lambda d, p: ((p / "code.py").write_text("x"),
                              git(p, "update-index", "--skip-worktree", "code.py")), "hidden-changes"),
    ("inner-worktree", lambda d, p: git(d.repo, "worktree", "add", "-q", "--detach", str(p / "ignored/w")),
     "nested-worktree"),
])
def test_anything_unfinished_keeps_the_worktree(dev: Dev, name, spoil, code):
    spoil(dev, dev.add(name))
    state, codes = dev.codes(name)
    assert state == "keep" and code in codes


def test_a_submodule_keeps_the_worktree(dev: Dev):
    path = dev.add("sub")
    git(path, "submodule", "--quiet", "add", str(dev.base / "demo.git"), "lib")
    git(path, "commit", "-qm", "submodule")
    git(path, "push", "-q", str(dev.base / "demo.git"), "HEAD:main")
    assert dev.codes("sub") == ("keep", {"submodule"})


def test_commits_only_the_worktrees_own_history_names_keep_it(dev: Dev):
    path = dev.add("tried", "--detach")
    commit(path)
    git(path, "reset", "-q", "--hard", "origin/main")
    assert dev.codes("tried") == ("keep", {"unique-commits"})
    on_branch = dev.add("amended")  # here the branch's own reflog, which stays, has them too
    commit(on_branch)
    git(on_branch, "reset", "-q", "--hard", "origin/main")
    assert dev.codes("amended") == ("removable", set())


def test_a_squash_merge_is_named_but_kept(dev: Dev):
    head = commit(dev.add("squashed"))
    commit(dev.add("moved-on"), "more.txt")
    dev.pulls = {"squashed": [(12, head)], "moved-on": [(13, "0" * 40)]}
    rows = dev.judge()
    assert rows["squashed"].keep[0]["code"] == "probably-merged" and "#12" in rows["squashed"].keep[0]["text"]
    assert rows["moved-on"].keep[0]["code"] == "unmerged" and "#13" in rows["moved-on"].keep[0]["text"]


def test_an_unreachable_server_leaves_only_its_own_repository_open(dev: Dev):
    other = dev.clone("other")
    dev.add("here")
    dev.add("there", repo=other)
    commit(dev.add("there-changed", repo=other))
    (dev.dev / "other.worktrees/there-changed/new.txt").write_text("x")
    git(other, "remote", "set-url", "origin", str(dev.base / "gone.git"))
    rows = dev.judge()
    assert rows["here"].state == "removable"
    assert rows["there"].state == "unknown" and rows["there"].unknown[0]["code"] == "server"
    assert rows["there-changed"].state == "keep"  # a certain reason outweighs an open one


def test_recent_use_keeps_the_worktree(dev: Dev):
    dev.age = 0
    path = dev.add("fresh")
    assert dev.codes("fresh") == ("keep", {"recently-used"})
    old = time.time() - LATER
    for folder, dirs, files in os.walk(path):
        for name in [*dirs, *files, "."]:
            os.utime(os.path.join(folder, name), (old, old))
    for name in ("HEAD", "index", "logs/HEAD", "ORIG_HEAD"):
        if (file := dev.repo / ".git/worktrees/fresh" / name).exists():
            os.utime(file, (old, old))
    assert dev.codes("fresh") == ("removable", set())
    os.utime(path / "code.py")
    assert dev.codes("fresh") == ("keep", {"recently-used"})


def test_sessions_containers_and_open_questions(dev: Dev):
    path = dev.add("w")
    dev.add("w-2")  # a longer name must not match
    dev.uses = wt.Uses(places=[(str(path / "src"), "codex session 1234")])
    rows = dev.judge()
    assert (rows["w"].state, rows["w-2"].state) == ("keep", "removable")
    dev.uses = wt.Uses(commands=[(f"vim {path}/code.py", "process 7 (vim)")])
    rows = dev.judge()
    assert (rows["w"].state, rows["w-2"].state) == ("keep", "removable")
    dev.uses = wt.Uses(mounted=[str(path)])
    assert [r.state for r in dev.judge().values()] == ["keep", "removable"]
    dev.uses = wt.Uses(mounted=[str(dev.dev)])
    assert {r.state for r in dev.judge().values()} == {"unknown"}
    dev.uses = wt.Uses(unknown=["processes cannot be read"])
    assert {r.state for r in dev.judge().values()} == {"unknown"}


# ------------------------------------------------------------------- ignored files

def make(root: Path, rel: str, data: str | bytes = "x") -> Path:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_bytes(data if isinstance(data, bytes) else data.encode())
    return root / rel


TAG = "Signature: 8a477f597d28d172789f06886806bc55\n# a comment\n"


def tool_caches(root: Path) -> None:
    make(root, "a/__pycache__/token.cpython-313.pyc", PYC_BYTES)
    make(root, "a/__pycache__/test_a.cpython-313-pytest-8.3.4.pyc", PYC_BYTES)
    for name in (".pytest_cache", ".ruff_cache", ".mypy_cache"):
        make(root, f"{name}/.gitignore", "# made by a tool\n*\n")
        make(root, f"{name}/CACHEDIR.TAG", TAG)
    make(root, ".pytest_cache/README.md", "# pytest cache directory #\n\nDo not commit.\n")
    make(root, ".pytest_cache/v/cache/nodeids", "[]")
    make(root, ".ruff_cache/0.14.2/1234567890")
    make(root, ".mypy_cache/3.13/pkg/secrets.data.json", "{}")
    make(root, ".mypy_cache/3.13/cache.db")


def environment(root: Path) -> None:
    """A small virtual environment as an installer leaves it."""
    site = ".venv/lib/python3.13/site-packages"
    make(root, ".venv/pyvenv.cfg", "home = /usr\n")
    make(root, ".venv/bin/activate", "# activate\n")
    (root / ".venv/bin/python").symlink_to("/usr/bin/python3")
    (root / ".venv/lib64").symlink_to("lib")
    rows = ["demo-1.dist-info/RECORD,,"]
    for rel, text in (("demo/__init__.py", "x = 1\n"), ("demo-1.dist-info/METADATA", "Name: demo\n")):
        make(root, f"{site}/{rel}", text)
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).decode().rstrip("=")
        rows.append(f"{rel},sha256={digest},{len(text)}")
    make(root, f"{site}/demo-1.dist-info/RECORD", "\n".join(rows) + "\n")
    make(root, f"{site}/demo/__pycache__/__init__.cpython-313.pyc", PYC_BYTES)


def test_what_the_tools_made_may_go(dev: Dev):
    path = dev.add("caches")
    tool_caches(path)
    environment(path)
    (path / "result").symlink_to("/nix/store/abc-demo")
    row = dev.judge()["caches"]
    assert row.state == "removable", row.keep + row.unknown
    assert row.drops == [".mypy_cache", ".pytest_cache", ".ruff_cache", ".venv", "a/__pycache__", "result"]


def bare(path: Path) -> None:
    git(path.parent, "init", "-q", "--bare", str(path))


def rewrite(path: Path) -> None:
    """Other content, same size and time, as `cp -p` would leave it."""
    before = path.stat()
    path.write_bytes(b"y" * before.st_size)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


OWN_FILES = {
    "env in .venv": lambda p: make(p, ".venv/etc/.env"),
    "database in .venv": lambda p: make(p, ".venv/data/app.sqlite"),
    "notes in .venv": lambda p: make(p, ".venv/my-notes.md"),
    "bare repository in .venv": lambda p: bare(p / ".venv/backup.git"),
    "link in .venv": lambda p: (p / ".venv/data").symlink_to("/home/someone/data"),
    "changed package in .venv": lambda p: rewrite(p / ".venv/lib/python3.13/site-packages/demo/__init__.py"),
    "module in .venv": lambda p: make(p, ".venv/lib/python3.13/site-packages/mine.py"),
    "source named pyc in .venv": lambda p: make(p, ".venv/lib/python3.13/site-packages/__pycache__/a.cpython-313.pyc"),
    "own setting in pyvenv.cfg": lambda p: make(p, ".venv/pyvenv.cfg", "home = /usr\nmy note\n"),
    "text in .lock": lambda p: make(p, ".venv/.lock", "mine"),
    "own script beside activate": lambda p: make(p, ".venv/bin/activate_mine"),
    "notes in .mypy_cache": lambda p: make(p, ".mypy_cache/notes.md"),
    "data in .mypy_cache": lambda p: make(p, ".mypy_cache/data.json"),
    "log in .pytest_cache": lambda p: make(p, ".pytest_cache/run.log"),
    "notes in the pytest readme": lambda p: make(p, ".pytest_cache/README.md", "# pytest cache directory #\n" + "x" * 500),
    "key in .ruff_cache": lambda p: make(p, ".ruff_cache/deploy.key"),
    "notes in __pycache__": lambda p: make(p, "a/__pycache__/notes.txt"),
    "folder in __pycache__": lambda p: make(p, "a/__pycache__/old/a.cpython-313.pyc", PYC_BYTES),
    "source named pyc": lambda p: make(p, "a/__pycache__/a.cpython-313.pyc", "print(1)"),
    "document in obj": lambda p: (make(p, "obj/plan.docx"), make(p, "app.csproj"),
                                  git(p, "add", "app.csproj"), git(p, "commit", "-qm", "project"),
                                  git(p, "push", "-q", "origin", "HEAD:main")),
    "link elsewhere": lambda p: (p / "result").symlink_to("/home/someone/data"),
}


@pytest.mark.parametrize("case", OWN_FILES)
def test_a_persons_file_inside_a_cache_keeps_the_worktree(dev: Dev, case):
    path = dev.add("w")
    tool_caches(path)
    environment(path)
    OWN_FILES[case](path)
    assert dev.codes("w") == ("keep", {"ignored-files"})


def own_files(path: Path) -> None:
    make(path, "web/node_modules/pkg/package.json", "{}")
    make(path, "web/node_modules/pkg/index.js", "mine")


@pytest.mark.parametrize("case", ["as installed", "cp -a", "cp -r", "rewritten record", "odd record", "no record"])
def test_node_modules_always_keeps_the_worktree(dev: Dev, cli, case):
    path = dev.add("w")
    source = dev.base / "source" if case.startswith("cp") else path
    own_files(source)
    record = {"packages": [] if case == "odd record" else {"node_modules/pkg": {}}}
    if case != "no record":
        make(source, "web/node_modules/.package-lock.json", json.dumps(record))
    if case.startswith("cp"):
        subprocess.run([*case.split(), str(source / "web"), str(path / "web")], check=True)
    dev.add("other")
    code, out, _ = cli("report", "--worktrees")
    assert code == 0 and "1 removable, 1 keep" in out
    assert "web/node_modules; delete that folder yourself if nothing in it is yours" in out


@pytest.mark.parametrize("copy", ["cp -a", "cp -r"])
def test_a_copied_environment_is_judged_by_content_not_by_time(dev: Dev, copy):
    source = dev.base / "source"
    environment(source)
    dev.add("clean")
    subprocess.run([*copy.split(), str(source / ".venv"), str(dev.dev / "demo.worktrees/clean/.venv")], check=True)
    rewrite(source / ".venv/lib/python3.13/site-packages/demo/__init__.py")
    dev.add("mine")
    subprocess.run([*copy.split(), str(source / ".venv"), str(dev.dev / "demo.worktrees/mine/.venv")], check=True)
    rows = dev.judge()
    assert rows["clean"].state == "removable", rows["clean"].keep
    assert rows["mine"].keep[0]["code"] == "ignored-files" and "changed since" in rows["mine"].keep[0]["text"]


def test_an_environment_edited_later_is_kept(tmp_path: Path, monkeypatch):
    environment(tmp_path)
    assert wt.cache_problem(tmp_path, ".venv") is None
    monkeypatch.setattr(wt, "INSTALL_SECONDS", 0.01)
    time.sleep(0.05)
    make(tmp_path, ".venv/bin/activate", "export TOKEN=1\n")
    assert "changed after" in wt.cache_problem(tmp_path, ".venv")


def test_use_of_a_cache_counts_as_use(dev: Dev):
    path = dev.add("w")
    tool_caches(path)
    os.utime(path / ".ruff_cache/0.14.2/1234567890", (time.time() + LATER,) * 2)
    assert dev.codes("w") == ("keep", {"recently-used"})


def test_reports_never_show_what_an_ignored_file_holds(dev: Dev, cli):
    (dev.add("env") / ".env").write_text("TOKEN=hunter2")
    saved = dev.base / "list.json"
    _, out, _ = cli("report", "--worktrees", "--output", str(saved))
    assert ".env" in out and "hunter2" not in out + saved.read_text()


# ----------------------------------------------------------------------- processes

def host_only():
    if os.readlink("/proc/self/ns/pid") != wt.HOST_PID_NAMESPACE:
        pytest.skip("runs in a container: other processes are hidden")


def test_a_process_in_the_folder_is_seen(dev: Dev, tmp_path: Path):
    host_only()
    path = dev.add("busy")
    child = subprocess.Popen(["sleep", "60"], cwd=path)
    try:
        uses = wt.process_uses(mounts=list)
        assert any(place == str(path) and f"process {child.pid} " in who for place, who in uses.places)
        dev.uses = wt.Uses(places=uses.places)
        assert dev.codes("busy") == ("keep", {"in-use"})
    finally:
        child.kill()
        child.wait()


def fake_proc(base: Path, namespace: str = wt.HOST_PID_NAMESPACE) -> Path:
    (base / "self/ns").mkdir(parents=True)
    (base / "self/ns/pid").symlink_to(namespace)
    return base


def hidden(proc: Path, pid: int, name: str, group: str, command: str = "x") -> None:
    (proc / str(pid)).mkdir()
    (proc / str(pid) / "comm").write_text(name + "\n")
    (proc / str(pid) / "cmdline").write_text(command)
    (proc / str(pid) / "cgroup").write_text(f"0::{group}\n")
    (proc / str(pid) / "fd").mkdir(mode=0)
    for link in ("cwd", "exe", "root"):
        (proc / str(pid) / link).symlink_to("/")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_hidden_processes(tmp_path: Path):
    proc = fake_proc(tmp_path / "a")
    hidden(proc, 2, "kthreadd", "/", command="")
    hidden(proc, 3, "sshd", "/system.slice/sshd.service")
    hidden(proc, 4, "ssh-agent", "/user.slice/user-1.slice/x")
    assert wt.process_uses(proc, mounts=list).unknown == []
    hidden(proc, 5, "app", "/system.slice/docker-abc.scope")
    assert wt.process_uses(proc, mounts=lambda: ["/data"]).mounted == ["/data"]

    def broken():
        raise OSError("no answer")
    assert "container" in wt.process_uses(proc, mounts=broken).unknown[0]
    hidden(proc, 6, "sudo", "/user.slice/user-1.slice/x")
    assert "sudo" in wt.process_uses(proc, mounts=list).unknown[0]
    assert wt.process_uses(fake_proc(tmp_path / "b", "pid:[4026532999]")).unknown


def test_sessions_come_from_the_workbench_stores(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude/sessions").mkdir(parents=True)
    (home / ".claude/projects/p").mkdir(parents=True)
    row = {"type": "user", "cwd": "/w/seen", "message": {"role": "user", "content": "hi"}}
    (home / ".claude/projects/p/abc.jsonl").write_text(json.dumps(row) + "\n")
    (home / f".claude/sessions/{os.getpid()}.json").write_text(json.dumps({"cwd": "/w/live"}))
    (home / ".claude/sessions/999999999.json").write_text(json.dumps({"cwd": "/w/ended"}))
    for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_DATA_HOME", "XDG_RUNTIME_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    uses = wt.session_uses(time.time() - 86400)
    assert {place for place, _ in uses.places} == {"/w/seen", "/w/live"}


# ------------------------------------------------------------------------ removing

def listing(dev: Dev, cli) -> tuple[Path, str, dict]:
    saved = dev.base / "list.json"
    code, out, _ = cli("report", "--worktrees", "--output", str(saved))
    doc = json.loads(saved.read_text())
    assert code == 0 and "nothing was removed" in out and doc["list_id"] in out
    return saved, doc["list_id"], doc


def test_removal_takes_the_confirmed_list_and_can_be_undone(dev: Dev, cli):
    path, stays = dev.add("done"), dev.add("dirty")
    (path / "__pycache__").mkdir()
    (path / "__pycache__/code.cpython-313.pyc").write_bytes(PYC_BYTES)
    loose = dev.add("loose", "--detach")
    (stays / "note.txt").write_text("x")
    head = git(path, "rev-parse", "HEAD")
    saved, ident, _ = listing(dev, cli)

    code, out, _ = cli("retire", "--worktrees", str(saved))
    assert code == 0 and "dry run" in out and path.exists()
    for extra in ([], ["--confirm", "0" * 16]):
        code, _, err = cli("retire", "--worktrees", str(saved), "--apply", *extra)
        assert code == 1 and "confirm" in err and path.exists()
    code, out, _ = cli("retire", "--worktrees", str(saved), "--apply", "--confirm", ident)
    assert code == 0, out
    assert not path.exists() and not loose.exists() and (stays / "note.txt").exists()
    assert git(dev.repo, "rev-parse", "done") == head  # the branch stays

    code, out, _ = cli("resolve", str(path))
    assert code == 0 and "recreate with" in out
    for gone, branch in ((path, "done"), (loose, "")):
        entry = artifacts.read_path_map(dev.root)[str(gone)]
        assert (entry["action"], entry["commit"], entry["branch"]) == ("removed", head, branch or None)
        subprocess.run(shlex.split(entry["recreate"]), check=True, capture_output=True)
        assert git(gone, "rev-parse", "HEAD") == head and git(gone, "branch", "--show-current") == branch


def test_an_edited_list_is_refused(dev: Dev, cli):
    path, dirty = dev.add("done"), dev.add("dirty")
    (dirty / "note.txt").write_text("x")
    saved, ident, doc = listing(dev, cli)
    doc["removable"].append({**doc["removable"][0], "path": str(dirty)})
    saved.write_text(json.dumps(doc))
    code, _, err = cli("retire", "--worktrees", str(saved), "--apply", "--confirm", ident)
    assert code == 1 and "changed after" in err and path.exists() and dirty.exists()


@pytest.mark.parametrize("change", [
    lambda d, p: (p / "late.txt").write_text("x"),
    lambda d, p: (p / ".env").write_text("x"),
    lambda d, p: ((p / "__pycache__").mkdir(), (p / "__pycache__/a.cpython-313.pyc").write_bytes(PYC_BYTES)),
    lambda d, p: make(p, ".ruff_cache/0.14.2/2"),
    lambda d, p: rewrite(p / ".ruff_cache/0.14.2/1"),
    lambda d, p: commit(p),
    lambda d, p: git(p, "switch", "-qc", "other"),
    lambda d, p: git(d.repo, "worktree", "lock", str(p)),
    lambda d, p: d.uses.places.append((str(p), "process 7 (bash)")),
    lambda d, p: git(d.repo, "remote", "set-url", "origin", str(d.base / "gone.git")),
])
def test_a_change_between_list_and_removal_keeps_it_and_the_rest_goes(dev: Dev, cli, change):
    path, other = dev.add("a-first"), dev.add("b-second", repo=dev.clone("other"))
    make(path, ".ruff_cache/0.14.2/1")
    saved, ident, _ = listing(dev, cli)
    change(dev, path)
    code, out, _ = cli("retire", "--worktrees", str(saved), "--apply", "--confirm", ident)
    assert code == 1 and f"kept: {path}" in out
    assert (path / "code.py").exists() and not other.exists()


@pytest.mark.parametrize("name", [".env", ".ruff_cache/0.14.2/1"])
def test_a_file_that_appears_at_the_last_moment_keeps_it(dev: Dev, cli, monkeypatch, name):
    """After all checks, while the record is written: Git would delete this ignored file silently."""
    path = dev.add("done")
    saved, ident, _ = listing(dev, cli)
    append = artifacts.append_path_map

    def late(root, entry):
        append(root, entry)
        make(path, name)
    monkeypatch.setattr(artifacts, "append_path_map", late)
    code, out, _ = cli("retire", "--worktrees", str(saved), "--apply", "--confirm", ident)
    assert code == 1 and "kept" in out and (path / name).exists()
    assert artifacts.read_path_map(dev.root)[str(path)]["action"] == "kept"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can delete everything")
def test_a_removal_that_fails_halfway_is_reported_and_not_finished_by_other_means(dev: Dev, cli, monkeypatch):
    seed = dev.base / "demo-seed"
    (seed / "stuck").mkdir()
    commit(seed, "stuck/file.txt")
    git(seed, "push", "-q", str(dev.base / "demo.git"), "main")
    git(dev.repo, "fetch", "-q")
    path, other = dev.add("a-half"), dev.add("b-whole")
    saved, ident, _ = listing(dev, cli)
    append = artifacts.append_path_map

    def protect(root, entry):  # after every check
        append(root, entry)
        if path.exists():
            (path / "stuck").chmod(0o555)
    monkeypatch.setattr(artifacts, "append_path_map", protect)
    try:
        code, out, _ = cli("retire", "--worktrees", str(saved), "--apply", "--confirm", ident)
    finally:
        (path / "stuck").chmod(0o755)
    assert code == 1 and f"partly-removed: {path}" in out and f"removed: {other}" in out
    assert (path / "stuck/file.txt").exists() and not other.exists()
    assert artifacts.read_path_map(dev.root)[str(path)]["action"] == "partly-removed"


PROTECT = {
    "folder": lambda p: (p / "docs").chmod(0o555),
    "file": lambda p: (p / "code.py").chmod(0o444),
    "worktree": lambda p: p.chmod(0o555),
    "parent": lambda p: p.parent.chmod(0o555),
    "folder in a cache": lambda p: (p / ".ruff_cache/0.14.2").chmod(0o555),
}


def writable_again(path: Path) -> None:
    path.parent.chmod(0o755)
    for folder, _, _ in os.walk(path):
        os.chmod(folder, 0o755)


@pytest.fixture
def with_docs(dev: Dev) -> Path:
    make(dev.base / "demo-seed", "docs/a.txt")
    git(dev.base / "demo-seed", "add", ".")
    git(dev.base / "demo-seed", "commit", "-qm", "docs")
    git(dev.base / "demo-seed", "push", "-q", str(dev.base / "demo.git"), "main")
    git(dev.repo, "fetch", "-q")
    path = dev.add("w")
    make(path, ".ruff_cache/0.14.2/1").chmod(0o444)  # an ordinary read-only file of a tool
    return path


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everything")
@pytest.mark.parametrize("what", PROTECT)
def test_a_write_protected_worktree_is_kept(dev: Dev, with_docs: Path, what):
    assert dev.codes("w") == ("removable", set())
    PROTECT[what](with_docs)
    try:
        row = dev.judge()["w"]
        assert row.state == "keep"
        assert "write-protected" in {reason["code"] for reason in row.keep}
    finally:
        writable_again(with_docs)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everything")
@pytest.mark.parametrize("args", [(), ("--detach",)])
def test_an_unregistered_but_whole_worktree_can_be_registered_again(dev: Dev, cli, monkeypatch, args):
    path = dev.add("it's whole", *args) if args else dev.add("it's whole", "-b", "whole")
    head = git(path, "rev-parse", "HEAD")
    saved, ident, _ = listing(dev, cli)
    append = artifacts.append_path_map

    def protect(root, entry):  # after every check
        append(root, entry)
        path.chmod(0o555)
    monkeypatch.setattr(artifacts, "append_path_map", protect)
    code, out, _ = cli("retire", "--worktrees", str(saved), "--apply", "--confirm", ident, "--json")
    result = json.loads(out)["results"][0]
    assert code == 1 and result["result"] == "partly-removed" and "every file is still there" in result["error"]
    assert str(path) not in git(dev.repo, "worktree", "list")
    subprocess.run(["bash", "-c", result["error"].split("register it again with: ")[1]], check=True,
                   capture_output=True, env={**os.environ, "TMPDIR": str(dev.base)})
    path.chmod(0o755)
    assert str(path) in git(dev.repo, "worktree", "list") and git(path, "status", "--porcelain") == ""
    assert git(path, "rev-parse", "HEAD") == head
    assert git(path, "branch", "--show-current") == ("" if args else "whole")
    assert not list(dev.base.glob("tmp.*"))


def test_git_refusing_leaves_it_untouched(dev: Dev, cli, monkeypatch):
    path = dev.add("done")
    saved, ident, _ = listing(dev, cli)
    real, calls = wt.git, []

    def refusing(where, *args, **options):
        if args[:2] == ("worktree", "remove"):
            calls.append(args)
            return 128, "", "fatal: refused"
        return real(where, *args, **options)
    monkeypatch.setattr(wt, "git", refusing)
    code, out, _ = cli("retire", "--worktrees", str(saved), "--apply", "--confirm", ident)
    assert code == 1 and f"untouched: {path} (fatal: refused)" in out and (path / "code.py").exists()
    assert calls == [("worktree", "remove", str(path))]  # once, without force


def test_a_second_run_waits_for_no_one_and_claims_nothing(dev: Dev, cli, monkeypatch):
    path = dev.add("done")
    saved, ident, _ = listing(dev, cli)
    apply = ("retire", "--worktrees", str(saved), "--apply", "--confirm", ident)
    handle = os.open(dev.repo / ".git", os.O_RDONLY)
    fcntl.flock(handle, fcntl.LOCK_EX)
    code, out, err = cli(*apply)
    assert code == 1 and "another run" in err and "removed:" not in out and path.exists()
    os.close(handle)
    real = wt.git

    def overtaken(where, *args, **options):  # someone's own `git worktree remove` comes first
        if args[:2] == ("worktree", "remove"):
            real(where, *args, **options)
        return real(where, *args, **options)
    monkeypatch.setattr(wt, "git", overtaken)
    code, out, _ = cli(*apply)
    assert code == 1 and f"gone: {path}" in out and "\nremoved:" not in "\n" + out


def test_only_a_servers_address_counts(dev: Dev, cli):
    ok = wt.address_problem
    for url in ("https://example.org/a/b.git", "ssh://git@example.org:2222/a/b.git", "git@example.org:a/b.git",
                "example-alias:a/b.git"):
        assert ok(url, url) is None, url
    for url in ("/srv/demo.git", "../demo.git", "file:///srv/demo.git", "ext::sh -c x", ""):
        assert ok(url, url), url
    assert "insteadOf" in ok("https://example.org/a/b.git", "https://elsewhere.example/a/b.git")
    assert wt.shown_address("https://me:pw@example.org/a.git?t=1") == "https://example.org/a.git"

    dev.add("w")
    _, out, _ = cli("report", "--worktrees")
    assert f"demo  {dev.base / 'demo.git'}  main at " in out
    row = dev.survey(address=wt.address_problem).scan()[0][0]
    assert row.state == "unknown" and "local path" in row.unknown[0]["text"]
    git(dev.repo, "remote", "set-url", "origin", "https://example.org/demo.git")
    git(dev.repo, "config", f"url.{dev.base}/.insteadOf", "https://example.org/")
    look = dev.survey(address=wt.address_problem)
    row = look.scan()[0][0]
    assert row.state == "unknown" and "insteadOf" in row.unknown[0]["text"]
    assert look.mains[dev.repo].address == str(dev.base / "demo.git")  # the one really used


def test_a_process_that_sees_other_paths_is_found_by_inode(dev: Dev, tmp_path: Path):
    path = dev.add("w")
    (path / "__pycache__").mkdir()
    folder = (path / "__pycache__").stat()
    dev.uses = wt.Uses(inodes={(folder.st_dev, folder.st_ino): "process 7 (bash)"})
    assert dev.codes("w") == ("keep", {"in-use"})

    proc = fake_proc(tmp_path / "proc")
    (proc / "self/ns/mnt").symlink_to("mnt:[1]")
    hidden(proc, 7, "bash", "/user.slice/x")
    (proc / "7/fd").chmod(0o755)
    (proc / "7/ns").mkdir()
    (proc / "7/ns/mnt").symlink_to("mnt:[2]")
    (proc / "7/cwd").unlink()
    (proc / "7/cwd").symlink_to(path)
    found = path.stat()
    assert (found.st_dev, found.st_ino) in wt.process_uses(proc, mounts=list).inodes


def test_usage_errors(dev: Dev, cli):
    assert cli("retire")[0] == 2
    assert cli("retire", "_artifacts/x/y", "--worktrees", "l.json")[0] == 2
    assert cli("retire", "--worktrees", "l.json", "--delete")[0] == 2
    assert cli("report", "--worktrees", "--check")[0] == 2
    assert cli("retire", "--worktrees", str(dev.base / "none.json"))[0] == 1


def test_the_real_command_finds_its_modules(dev: Dev):
    dev.add("fresh")
    proc = subprocess.run([sys.executable, str(SCRIPTS / "artifacts.py"), "--root", str(dev.root), "report",
                           "--worktrees", "--json"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["counts"]["keep"] == 1
