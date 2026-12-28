"""Acceptance of `agentops undo`: real Git repositories, hooks fed as the harnesses feed them."""
from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import undo  # noqa: E402

ODD = ["with space.txt", "new\nline.txt", "star*[a]?.txt", ":(top)x.txt", "-dash", "tab\tquote\".txt", "ünï.txt"]


class Folder:
    def __init__(self, base: Path, name: str = "garden"):
        self.top, self.store = base / name, base / "store"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(AGENTOPS_UNDO_HOME=str(self.store), AGENTOPS_UNDO_LIMIT="30", HOME=str(base), GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="Ana", GIT_AUTHOR_EMAIL="ana@example.org",
                        GIT_COMMITTER_NAME="Ana", GIT_COMMITTER_EMAIL="ana@example.org")

    def start(self) -> "Folder":
        self.top.mkdir()
        self.git("init", "-q", "-b", "main")
        for name, text in {"plan.py": "plan 1\n", "notes.txt": "notes 1\n", "lib/seed.py": "seed\n",
                           ".gitignore": "*.log\nbuild/\n.env\n"}.items():
            self.write(name, text)
        self.git("add", "-A")
        self.git("commit", "-qm", "first")
        return self

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", *args], cwd=cwd or self.top, env=self.env, check=True, capture_output=True,
                              text=True, errors="surrogateescape").stdout

    def sh(self, script: str) -> None:
        subprocess.run(["bash", "-ec", script], cwd=self.top, env=self.env, check=True, capture_output=True)

    def write(self, name: str, text: str | bytes) -> None:
        path = self.top / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode() if isinstance(text, str) else text)

    def read(self, name: str) -> str:
        return (self.top / name).read_text()

    def run(self, *args: str, stdin: str | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(SCRIPTS / "undo.py"), *args], cwd=cwd or self.top, env=self.env,
                              input=stdin or "", capture_output=True, text=True, timeout=60)

    def hook(self, event: str, session: str = "ana-session", key: str = "p1", cwd: Path | None = None, **more) -> str:
        done = subprocess.run([sys.executable, "-SE", str(SCRIPTS / "turn_undo/hook.py")], env=self.env, text=True,
                              capture_output=True, timeout=60, input=json.dumps(
            {"hook_event_name": event, "session_id": session, "prompt_id": key, "cwd": str(cwd or self.top), **more}))
        assert done.returncode == 0 and not done.stderr, done.stderr
        if event == "UserPromptSubmit" and "tool" not in more:
            return done.stdout + self.tool("make", session, key, cwd)
        return done.stdout

    def tool(self, command: str, session: str = "ana-session", key: str = "p1", cwd: Path | None = None, **more) -> str:
        """The event before a shell command."""
        return self.hook("PreToolUse", session, key, cwd, tool_name="Bash", tool_input={"command": command}, **more)

    def turn(self, script: str, session: str = "ana-session", key: str = "p1") -> None:
        assert self.hook("UserPromptSubmit", session, key) == ""
        self.sh(script)
        assert self.hook("Stop", session, key) == ""

    def preview(self, *args: str) -> dict:
        done = self.run("turn", *args, "--dry-run", "--json")
        assert done.stdout, done.stderr
        return json.loads(done.stdout)

    def undo(self, *args: str) -> dict:
        plan = self.preview(*args)
        done = self.run("turn", str(plan["turn"]), *[a for a in args if a != str(plan["turn"])], "--confirm", plan["confirm"], "--json")
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(done.stdout)

    def picture(self) -> dict:
        """Everything the user could see: files, modes, links, staged state, branch, history, stash."""
        files = {}
        for base, folders, names in os.walk(self.top):
            if ".git" in folders:
                folders.remove(".git")
            for name in names + [f for f in folders if os.path.islink(os.path.join(base, f))]:
                path = os.path.join(base, name)
                mode = os.lstat(path).st_mode
                files[os.path.relpath(path, self.top)] = (
                    oct(mode), os.readlink(path) if stat.S_ISLNK(mode) else Path(path).read_bytes())
        return {"files": files, "index": self.git("ls-files", "-s", "-t", "-z"), "refs": self.git("for-each-ref"),
                "head": self.git("symbolic-ref", "HEAD"), "stash": self.git("stash", "list"),
                "status": self.git("status", "--porcelain=v2", "-z")}


@pytest.fixture
def garden(tmp_path) -> Folder:
    return Folder(tmp_path).start()


# --- the acceptance tests of the description ---

def test_shell_changes_go_back_and_forth(garden):
    garden.write("mine.txt", "my own new file\n")
    garden.write("notes.txt", "my unsaved edit\n")
    before = garden.picture()
    garden.turn("rm plan.py; mv lib/seed.py lib/moved.py; echo more >> notes.txt; mkdir -p new/deep; echo x > new/deep/f.txt")
    after = garden.picture()
    receipt = garden.undo()
    assert garden.picture() == before
    assert not (garden.top / "new").exists() and garden.read("mine.txt") == "my own new file\n"
    garden.undo(str(receipt["undo"]))
    assert garden.picture() == after


def test_saving_changes_nothing_visible(garden):
    garden.write("plan.py", "staged\n")
    garden.git("add", "plan.py")
    garden.write("plan.py", "unstaged\n")
    index = (garden.top / ".git/index").read_bytes()
    before = garden.picture()
    garden.turn("true")
    assert garden.picture() == before
    garden.git("fsck", "--strict")
    assert index[:4] == (garden.top / ".git/index").read_bytes()[:4]


def test_staged_and_unstaged_versions_are_both_kept(garden):
    garden.write("plan.py", "staged\n")
    garden.git("add", "plan.py")
    garden.write("plan.py", "unstaged\n")
    garden.write("coming.txt", "x\n")
    garden.git("add", "-N", "coming.txt")
    before = garden.picture()
    garden.turn("echo agent > plan.py; git add -A; git gc -q --prune=now; git rm -q --cached notes.txt")
    after = garden.picture()
    receipt = garden.undo()
    assert garden.git("show", ":plan.py") == "staged\n"
    assert garden.picture() == before
    garden.undo(str(receipt["undo"]))
    assert garden.picture() == after


def test_ignored_file_in_the_way_is_refused(garden):
    garden.turn("rm plan.py")
    garden.write(".git/info/exclude", "plan.py\n")
    garden.write("plan.py", "precious and ignored\n")
    garden.git("rm", "-q", "--cached", "plan.py")
    before = garden.picture()
    done = garden.run("turn", "--confirm", "x")
    assert done.returncode == 5 and "nothing was changed" in done.stderr and "plan.py" in done.stdout
    assert garden.picture() == before


def test_folder_with_ignored_file_in_the_way_is_refused(garden):
    garden.turn("rm notes.txt; mkdir notes.txt; echo a > notes.txt/a; echo b > notes.txt/b.log")
    before = garden.picture()
    done = garden.run("turn")
    assert done.returncode == 5 and "b.log is in the way" in done.stdout
    assert garden.picture() == before


def test_folder_replaced_by_a_link_and_committed(garden):
    garden.turn("mv lib elsewhere; ln -s elsewhere lib; git add -A; git commit -qm agent")
    after = garden.picture()
    receipt = garden.undo()
    assert garden.read("lib/seed.py") == "seed\n" and not (garden.top / "elsewhere").exists()
    garden.undo(str(receipt["undo"]))
    assert garden.picture() == after


def test_an_edit_during_the_preview_stops_it(garden):
    garden.turn("echo agent > plan.py; echo agent > notes.txt")
    code = garden.preview()["confirm"]
    garden.write("plan.py", "agent and me\n")
    done = garden.run("turn", "--confirm", code)
    assert done.returncode == 5 and "changed again after the turn" in done.stdout
    assert garden.read("plan.py") == "agent and me\n" and garden.read("notes.txt") == "agent\n"
    # The rest can still go back when the person says so.
    garden.undo("--except", "plan.py")
    assert garden.read("plan.py") == "agent and me\n" and garden.read("notes.txt") == "notes 1\n"


def test_later_edits_elsewhere_survive(garden):
    garden.turn("echo agent > plan.py")
    garden.write("notes.txt", "written after the turn\n")
    garden.write("later.txt", "also\n")
    garden.undo()
    assert garden.read("plan.py") == "plan 1\n"
    assert garden.read("notes.txt") == "written after the turn\n" and garden.read("later.txt") == "also\n"


def test_worktrees_do_not_mix(garden, tmp_path):
    other = Folder(tmp_path, "shed")
    garden.git("worktree", "add", "-q", "-b", "shed", str(other.top))
    garden.hook("UserPromptSubmit", "one")
    other.hook("UserPromptSubmit", "two")
    garden.write("plan.py", "one\n")
    other.write("plan.py", "two\n")
    garden.hook("Stop", "one")
    other.hook("Stop", "two")
    garden.undo()
    assert garden.read("plan.py") == "plan 1\n" and other.read("plan.py") == "two\n"
    other.undo()
    assert other.read("plan.py") == "plan 1\n" and not other.git("status", "--porcelain")


def test_odd_names_links_and_modes(garden):
    for number, name in enumerate(ODD):
        garden.write(name, f"{number}\n")
    garden.git("add", "-A")
    garden.git("commit", "-qm", "odd")
    raw = os.path.join(os.fsencode(garden.top), b"latin\xe9.txt")
    Path(os.fsdecode(raw)).write_text("not utf-8\n")
    os.symlink("plan.py", garden.top / "link")
    os.symlink("/nowhere/at all", garden.top / "dangling")
    garden.write("run.sh", "#!/bin/sh\n")
    os.chmod(garden.top / "run.sh", 0o750)
    before = garden.picture()
    garden.turn(r'''for f in *.txt ./-dash ./:*; do echo agent >> "$f"; done; rm -- ./-dash; chmod -x run.sh
                    rm link dangling; echo file > link; mkdir dangling; echo y > dangling/y; chmod +x plan.py''')
    after = garden.picture()
    receipt = garden.undo()
    assert garden.picture() == before
    garden.undo(str(receipt["undo"]))
    assert garden.picture() == after


def test_a_push_of_everything_carries_nothing(garden, tmp_path):
    garden.turn("echo agent-only-text > new.txt; echo changed > plan.py")
    garden.undo()
    garden.git("init", "-q", "--bare", str(tmp_path / "remote"))
    garden.git("push", "-q", "--mirror", str(tmp_path / "remote"))
    assert garden.git("for-each-ref", cwd=tmp_path / "remote").count("\n") == 1
    objects = garden.git("cat-file", "--batch-all-objects", "--batch-check", cwd=tmp_path / "remote")
    assert objects == garden.git("cat-file", "--batch-all-objects", "--batch-check")


# --- secrets, ignored and left-out files ---

def stored(garden) -> bytes:
    import zlib
    out = b""
    for path in garden.store.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            out += zlib.decompress(data) if path.parent.name == "states" else data
    return out


def test_secrets_never_reach_the_store(garden):
    key = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nMARKER-key\n"
    garden.write(".env", "MARKER-ignored\n")
    garden.write("deploy/.env.local", "MARKER-env\n")
    garden.write("id_ed25519", "MARKER-id\n")
    garden.write("harmless.txt", key)
    garden.write("token.txt", "gh" + "p_" + "a1B2" * 9 + " MARKER-token\n")
    garden.git("add", "deploy", "harmless.txt")
    before = garden.picture()
    garden.turn("echo MARKER-more >> .env; echo MARKER-more >> id_ed25519; echo MARKER-new > server.pem; echo x > plan.py")
    plan = garden.preview()
    assert {e["path"] for e in plan["cannot_take_back"]} == {"id_ed25519", "server.pem"}
    garden.undo()
    assert b"MARKER" not in stored(garden)
    assert garden.read("plan.py") == "plan 1\n" and garden.read("server.pem") == "MARKER-new\n"
    assert garden.picture()["index"] == before["index"]


def test_tracked_secret_stops_the_undo_until_left_out(garden):
    garden.write("app.env", "A=1\n")
    garden.git("add", "app.env")
    garden.git("commit", "-qm", "env")
    garden.turn("echo B=2 >> app.env; echo x > plan.py")
    done = garden.run("turn")
    assert done.returncode == 5 and "looks like a secret" in done.stdout
    garden.undo("--except", "app.env")
    assert garden.read("app.env") == "A=1\nB=2\n" and garden.read("plan.py") == "plan 1\n"


def test_file_that_was_ignored_before_is_never_removed(garden):
    garden.write("precious.log", "mine\n")
    garden.write("build/out", "mine\n")
    garden.turn("echo > .gitignore")
    plan = garden.preview()
    assert {e["path"] for e in plan["cannot_take_back"]} >= {"precious.log", "build/out"} and not plan["remove"]
    garden.undo()
    assert garden.read("precious.log") == "mine\n" and garden.read("build/out") == "mine\n"


def test_vanished_ignored_file_is_named(garden):
    garden.write(".env", "A=1\n")
    garden.turn("rm .env; echo x > plan.py")
    assert [e["path"] for e in garden.preview()["cannot_take_back"]] == [".env"]


def test_large_and_crowded_are_left_out_and_named(garden):
    garden.turn("""head -c 11000000 /dev/zero > big.bin; mkdir -p many/sub; echo x > few.txt
                   for i in $(seq 1100); do : > many/sub/$i; done""")
    plan = garden.preview()
    assert [e["path"] for e in plan["remove"]] == ["few.txt"]
    assert {e["path"] for e in plan["cannot_take_back"]} == {"big.bin", "many/sub/"}
    garden.undo()
    assert (garden.top / "big.bin").exists() and (garden.top / "many/sub/7").exists()


def test_nested_repository_and_submodule_are_left_alone(garden, tmp_path):
    other = Folder(tmp_path, "tool").start()
    garden.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(other.top), "sub")
    garden.git("commit", "-qm", "sub")
    garden.turn("git init -q nested; echo a > nested/a; echo a > sub/plan.py; echo x > plan.py")
    assert [e["path"] for e in garden.preview()["cannot_take_back"]] == ["nested/"]
    garden.undo()
    assert garden.read("nested/a") == "a\n" and garden.read("sub/plan.py") == "a\n" and garden.read("plan.py") == "plan 1\n"


# --- Git state ---

def test_commit_in_the_turn_stays(garden):
    garden.turn("echo agent > plan.py; echo n > new.txt; git add -A; git commit -qm agent")
    head = garden.git("rev-parse", "HEAD")
    plan = garden.preview()
    assert any("1 commit(s) made since stay" in n for n in plan["notes"])
    garden.undo()
    assert garden.git("rev-parse", "HEAD") == head
    assert garden.read("plan.py") == "plan 1\n" and not (garden.top / "new.txt").exists()
    assert garden.git("show", ":plan.py") == "plan 1\n"


def test_commit_by_the_person_after_the_turn(garden):
    garden.turn("echo agent > plan.py")
    garden.git("commit", "-qam", "kept")
    garden.undo()
    assert garden.read("plan.py") == "plan 1\n" and garden.git("show", "HEAD:plan.py") == "agent\n"


def test_other_branch_is_refused(garden):
    garden.turn("echo agent > plan.py; git switch -qc elsewhere")
    before = garden.picture()
    done = garden.run("turn")
    assert done.returncode == 5 and "git switch main" in done.stderr
    assert garden.picture() == before
    garden.git("switch", "-q", "main")
    garden.undo()
    assert garden.read("plan.py") == "plan 1\n"


@pytest.mark.parametrize("prepare, reason", [
    ("git checkout -qb side; echo s > plan.py; git commit -qam s; git checkout -q main; echo m > plan.py; "
     "git commit -qam m; git merge side || true", "unfinished"),
    ("git checkout -q --orphan fresh", "no commit"),
])
def test_no_save_point_with_the_reason_once(garden, prepare, reason):
    garden.sh(prepare)
    said = json.loads(garden.hook("UserPromptSubmit"))["systemMessage"]
    assert reason in said
    assert garden.hook("Stop") == "" and garden.hook("UserPromptSubmit", key="p2") == ""
    assert reason in garden.hook("UserPromptSubmit", session="another")


def test_running_git_command_is_refused(garden):
    garden.turn("echo agent > plan.py")
    garden.write(".git/index.lock", "")
    done = garden.run("turn", "--confirm", garden.preview()["confirm"])
    assert done.returncode == 75 and garden.read("plan.py") == "agent\n"
    [store] = {p.parent for p in garden.store.glob("*/folder.json")}
    garden.write(".git/index.lock", f"agentops undo {store}\n")
    garden.undo()
    assert garden.read("plan.py") == "plan 1\n" and not (garden.top / ".git/index.lock").exists()


def test_line_endings_are_exact(garden):
    garden.write(".gitattributes", "* text=auto\n")
    garden.write("dos.txt", b"one\r\ntwo\r\n")
    garden.git("add", "-A")
    garden.git("commit", "-qm", "dos")
    assert garden.git("status", "--porcelain") == ""
    garden.turn("printf 'agent\\n' > dos.txt; rm plan.py")
    garden.undo()
    assert (garden.top / "dos.txt").read_bytes() == b"one\r\ntwo\r\n" and garden.read("plan.py") == "plan 1\n"


def test_lfs_file_is_exact(garden):
    # The driver stands in for the real one, which not every machine has.
    garden.write("text.rot", "abc\n")
    garden.write(".gitattributes", "*.rot filter=lfs\n")
    oid = subprocess.run(["git", "hash-object", "-w", "--stdin"], input="pointer\n", cwd=garden.top, env=garden.env,
                         capture_output=True, text=True).stdout.strip()
    garden.git("add", ".gitattributes")
    garden.git("update-index", "--add", "--cacheinfo", f"100644,{oid},text.rot")
    garden.git("commit", "-qm", "rot")
    garden.git("update-index", "--assume-unchanged", "text.rot")  # clean, as with the real driver
    garden.turn("git update-index --no-assume-unchanged text.rot; echo agent > text.rot")
    garden.undo()
    assert garden.read("text.rot") == "abc\n"


# --- several turns and sessions ---

def test_older_turn_needs_later_ones_first(garden):
    garden.turn("echo one > plan.py", key="p1")
    garden.turn("echo two > plan.py", key="p2")
    first, second = sorted(t["id"] for t in json.loads(garden.run("list", "--json").stdout)["turns"])
    assert garden.run("turn", str(first)).returncode == 5
    assert garden.undo()["turn"] == second
    assert garden.undo()["turn"] == first
    assert garden.read("plan.py") == "plan 1\n"
    assert garden.run("turn").returncode == 3


def test_two_sessions_in_one_folder_are_not_guessed_apart(garden):
    garden.hook("UserPromptSubmit", "one")
    garden.hook("UserPromptSubmit", "two")
    garden.write("plan.py", "one\n")
    garden.write("notes.txt", "two\n")
    garden.hook("Stop", "one")
    garden.hook("Stop", "two")
    for session in ("one", "two"):
        done = garden.run("turn", "--session", session)
        assert done.returncode == 5 and "may also have worked here" in done.stdout
    garden.undo("--session", "one", "--only", "plan.py")
    assert garden.read("plan.py") == "plan 1\n" and garden.read("notes.txt") == "two\n"


def test_interrupted_turn_without_end(garden):
    garden.hook("UserPromptSubmit")
    garden.write("plan.py", "half\n")
    plan = garden.preview()
    assert any("end was not recorded" in n for n in plan["notes"])
    garden.undo()
    assert garden.read("plan.py") == "plan 1\n"


def test_subagent_and_foreign_stops_are_not_ends(garden):
    garden.hook("UserPromptSubmit")
    garden.hook("Stop", agent_id="helper")
    garden.hook("Stop", session="another")
    assert not json.loads(garden.run("list", "--json").stdout)["turns"][0]["end_recorded"]
    garden.hook("Interrupt")
    assert json.loads(garden.run("list", "--json").stdout)["turns"][0]["end_recorded"]


def test_turn_that_ends_in_another_folder(garden, tmp_path):
    other = Folder(tmp_path, "shed").start()
    garden.hook("UserPromptSubmit", cwd=garden.top / "lib")
    garden.write("plan.py", "agent\n")
    garden.hook("Stop", cwd=other.top)
    assert json.loads(garden.run("list", "--json").stdout)["turns"][0]["end_recorded"]
    assert not json.loads(other.run("list", "--json").stdout)["turns"]
    garden.undo()
    assert garden.read("plan.py") == "plan 1\n"


def test_unsaved_or_long_turn_of_another_session_stops_the_undo(garden):
    garden.write(".git/MERGE_HEAD", garden.git("rev-parse", "HEAD"))
    assert "unfinished" in garden.hook("UserPromptSubmit", "two")
    (garden.top / ".git/MERGE_HEAD").unlink()
    garden.turn("echo one > plan.py; echo two > theirs.txt", session="one")
    garden.hook("Stop", "two")
    done = garden.run("turn")
    assert done.returncode == 5 and "two may also have worked here" in done.stdout
    assert garden.run("turn", "--only", ".").returncode == 5
    garden.turn("echo again > notes.txt", session="one", key="p2")
    garden.undo()
    assert garden.read("notes.txt") == "notes 1\n" and garden.read("theirs.txt") == "two\n"


def test_late_stop_does_not_claim_later_work(garden):
    garden.turn("echo agent > plan.py")
    garden.write("mine.txt", "mine\n")
    garden.hook("Stop")
    garden.hook("SessionEnd")
    garden.undo()
    assert garden.read("mine.txt") == "mine\n" and garden.read("plan.py") == "plan 1\n"


def test_stop_after_a_hook_sent_the_agent_back(garden, tmp_path):
    other = Folder(tmp_path, "shed").start()
    garden.turn("echo agent > plan.py")
    garden.tool(f"cd {other.top} && echo >> plan.py")
    garden.write("more.txt", "agent\n")
    other.write("plan.py", "agent\n")
    garden.hook("Stop", stop_hook_active=True)
    [turn] = json.loads(garden.run("list", "--everywhere", "--json").stdout)["turns"]
    assert len(turn["folders"]) == 2
    garden.undo(turn["id"])
    assert not (garden.top / "more.txt").exists() and garden.read("plan.py") == "plan 1\n" == other.read("plan.py")


# --- found in review ---

def test_edit_in_the_same_second_stays_visible_to_git(garden):
    for script in ("echo x > other.txt", "echo x > other.txt; git add other.txt"):
        while True:  # the edit must fall into the clock second of the staging
            time.sleep(1 - time.time() % 1)
            garden.write("racy.txt", "AAAA\n")
            garden.git("add", "racy.txt")
            garden.write("racy.txt", "BBBB\n")
            if int((garden.top / "racy.txt").stat().st_mtime) == int((garden.top / ".git/index").stat().st_mtime):
                break
        time.sleep(1.1)
        garden.turn(script)
        garden.undo()
        assert "AM racy.txt" in garden.git("status", "--porcelain")


def test_nothing_behind_a_restored_link_is_removed(garden, tmp_path):
    (tmp_path / "outside/e").mkdir(parents=True)
    os.symlink("../outside", garden.top / "d")
    garden.turn("rm d; mkdir -p d/e; echo x > d/e/f")
    garden.undo()
    assert (garden.top / "d").is_symlink() and (tmp_path / "outside/e").is_dir()


def test_file_that_lost_its_ignore_rule_is_not_copied(garden):
    garden.write("local.log", "MARKER\n")
    garden.turn("sed -i /log/d .gitignore; git add -A")
    garden.turn("echo x > plan.py", key="p2")
    assert b"MARKER" not in stored(garden)
    garden.undo()
    garden.undo("--except", "local.log")
    assert garden.read("local.log") == "MARKER\n" and "log" in garden.read(".gitignore")


@pytest.mark.parametrize("text", [
    "sk_" + "live_" + "a1B2" * 6, "AI" + "za" + "a1B2-" * 7, "GOC" + "SPX-" + "a1B2" * 6,
    "aws_secret_access" + '_key = "' + "a1B2" * 10 + '"', "postgres://app:" + "hunter2hunter2" + "@db/x",
    "ey" + "J0eXAiOiJKV1Qi.ey" + "JzdWIiOiIxMjM0.c2lnbmF0dXJlMTIz"])
def test_common_keys_are_recognised(text):
    assert undo.holds_secret(f"x = {text}\n".encode())


def test_ordinary_text_is_not_a_key():
    assert not undo.holds_secret(b"see https://example.org:8080/a@b, risk-free, postgres://u:postgres@db, sk-learn\n")


def test_interrupt_right_after_a_move(inside, monkeypatch):
    inside.turn("echo agent > plan.py; echo agent > notes.txt")
    before, code, real = inside.picture(), inside.preview()["confirm"], os.rename

    def rename(a, b):
        real(a, b)
        if str(b).endswith("old-1"):
            raise KeyboardInterrupt

    monkeypatch.setattr(undo.os, "rename", rename)
    assert undo.main(["turn", "--confirm", code]) == 1
    assert inside.picture() == before


def test_printed_command_is_safe_to_paste(garden):
    names = ["$(touch PWNED).txt", "ünï.txt"]
    garden.hook("UserPromptSubmit")
    for name in names:
        garden.write(name, "x\n")
    garden.hook("Stop")
    out = garden.run("turn", *[a for n in names for a in ("--only", n)]).stdout
    command = out.split("next: agentops undo ")[1]
    garden.sh(f"{sys.executable} {SCRIPTS / 'undo.py'} {command}")
    assert not (garden.top / "PWNED").exists() and not (garden.top / names[0]).exists()


# --- sessions that start above their repositories ---

@pytest.fixture
def yard(tmp_path):
    """A folder that is no repository, with three of them inside."""
    folders = [Folder(tmp_path, name).start() for name in ("garden", "shed", "my barn")]
    return tmp_path, *folders


def everywhere(folder, top, *args):
    return folder.run(*args, cwd=top)


def test_turn_over_several_repositories(yard):
    top, garden, shed, barn = yard
    before = [f.picture() for f in (garden, shed, barn)]
    assert garden.hook("UserPromptSubmit", cwd=top) == ""
    garden.tool("cd garden && rm plan.py; cd ../shed; echo x > new.txt", cwd=top)
    garden.sh("rm plan.py; echo x > ../shed/new.txt")
    garden.hook("PreToolUse", cwd=top, agent_id="helper", tool_name="Edit",
                tool_input={"file_path": str(barn.top / "plan.py"), "old_string": "a", "new_string": str(shed.top)})
    barn.write("plan.py", "helper\n")
    garden.hook("Stop", cwd=top)
    after = [f.picture() for f in (garden, shed, barn)]
    listing = everywhere(garden, top, "list").stdout
    assert "ana-sess:1" in listing and "garden, shed, my barn" in listing
    preview = everywhere(garden, top, "turn")
    assert all(str(f.top) in preview.stdout for f in (garden, shed, barn))
    assert "Covered are repositories that the agent's own commands and edits named" in preview.stdout
    command = preview.stdout.split("next: agentops undo ")[1].split()
    done = everywhere(garden, top, *command)
    assert done.returncode == 0, done.stderr
    assert [f.picture() for f in (garden, shed, barn)] == before
    again = done.stdout.split("next: agentops undo turn ")[1].split()[0]
    code = json.loads(everywhere(garden, top, "turn", again, "--json").stdout)["confirm"]
    assert everywhere(garden, top, "turn", again, "--confirm", code).returncode == 0
    assert [f.picture() for f in (garden, shed, barn)] == after


def test_one_folder_that_stops_stops_all(yard):
    top, garden, shed, _ = yard
    garden.hook("UserPromptSubmit", cwd=top)
    garden.tool("sed -i s/1/2/ garden/plan.py shed/plan.py", cwd=top)
    garden.write("plan.py", "agent\n")
    shed.write("plan.py", "agent\n")
    garden.hook("Stop", cwd=top)
    shed.write("plan.py", "mine\n")
    assert everywhere(garden, top, "turn").returncode == 5 and garden.read("plan.py") == "agent\n"
    code = json.loads(everywhere(garden, top, "turn", "--except", "shed", "--json").stdout)["confirm"]
    assert everywhere(garden, top, "turn", "--except", "shed", "--confirm", code).returncode == 0
    assert garden.read("plan.py") == "plan 1\n" and shed.read("plan.py") == "mine\n"


def test_failure_in_the_second_folder_says_what_is_done(yard, monkeypatch, capsys):
    top, garden, shed, _ = yard
    garden.hook("UserPromptSubmit", cwd=top)
    garden.tool("touch garden/x shed/x", cwd=top)
    garden.write("x", "")
    shed.write("x", "")
    garden.hook("Stop", cwd=top)
    for name, value in garden.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(top)
    assert undo.main(["turn", "--json"]) == 0
    code, real = json.loads(capsys.readouterr().out)["confirm"], undo.Exchange.ready
    monkeypatch.setattr(undo.Exchange, "ready", lambda self: real(self) if self.repo.top.endswith("garden") else boom())
    assert undo.main(["turn", "--confirm", code]) == 1
    said = capsys.readouterr()
    assert f"in 1 folder(s): 1 file(s) put back\n  {garden.top}\n" in said.out and f"not taken back in {shed.top}" in said.err
    assert not (garden.top / "x").exists() and (shed.top / "x").exists()
    monkeypatch.setattr(undo.Exchange, "ready", real)
    assert undo.main(["turn", "ana-sess:1", "--json"]) == 0
    assert undo.main(["turn", "ana-sess:1", "--confirm", json.loads(capsys.readouterr().out)["confirm"]]) == 0
    assert not (shed.top / "x").exists()
    said = capsys.readouterr().out
    assert f"Taken back earlier: {garden.top}\n  agentops undo turn ana-sess:2   # brings that back" in said and "ana-sess:3" in said
    for number in ("ana-sess:2", "ana-sess:3"):
        capsys.readouterr()
        undo.main(["turn", number, "--json"])
        assert undo.main(["turn", number, "--confirm", json.loads(capsys.readouterr().out)["confirm"]]) == 0
    assert (garden.top / "x").exists() and (shed.top / "x").exists()


@pytest.mark.parametrize("command, expected", [
    ("rm garden/plan.py", {"garden"}),
    ("cd shed\nrm -r lib", {"shed"}),
    ("git -C garden add x && git -C './my barn' status", {"garden", "my barn"}),
    ("echo x > my\\ barn/new/deep/file", {"my barn"}),
    ("D=$PWD/shed; rm \"$D/plan.py\"", {"shed"}),
    ("for d in */; do rm $d/plan.py; done", {"garden", "shed", "my barn"}),
    ("python3 - <<'E'\nopen('garden/a.txt','w')\nE", {"garden"}),
    ("cp --target-directory=shed x; tar -Cgarden", {"shed"}),
    ("*** Begin Patch\n*** Update File: shed/plan.py\n", {"shed"}),
    ("rm -rf *", {"garden", "shed", "my barn"}),
    ("echo $((3 * 4)) '* a bullet'", set()),
    ("echo hello / . .. '' $UNSET/x", set()),
    ("rm way/in/plan.py", {"garden"}),
])
def test_repositories_a_command_names(yard, monkeypatch, command, expected):
    top = yard[0]
    os.symlink("garden", top / "way")
    os.makedirs(top / "garden/in", exist_ok=True)
    monkeypatch.setenv("PWD", str(top))
    monkeypatch.setattr(undo.touch, "START", time.monotonic())
    found = undo.touch.touched({"tool_name": "Bash", "cwd": str(top), "tool_input": {"command": command}})[0]
    assert {os.path.basename(f) for f in found} == expected


def test_only_the_first_touch_saves(yard):
    top, garden, shed, _ = yard
    garden.hook("UserPromptSubmit", cwd=top)
    garden.tool("make -C garden", cwd=top)
    garden.write("plan.py", "agent\n")
    garden.tool("cat garden/plan.py", cwd=top)
    garden.hook("Stop", cwd=top)
    assert [s["kind"] for f in garden.store.glob("*/saves/*") for s in [json.loads(f.read_bytes())]].count("turn") == 1
    assert not undo_store(garden, shed).exists()


def undo_store(garden, folder) -> Path:
    import hashlib
    return garden.store / hashlib.sha256(os.fsencode(os.path.realpath(folder.top))).hexdigest()[:16]


def test_calls_at_the_same_time_wait_for_the_save(yard):
    top, garden, *_ = yard
    garden.hook("UserPromptSubmit", cwd=top)
    event = json.dumps({"hook_event_name": "PreToolUse", "session_id": "ana-session", "prompt_id": "p1", "cwd": str(top),
                        "tool_name": "Bash", "tool_input": {"command": "echo >> garden/plan.py"}})
    # Each call edits as soon as its own hook lets it.
    script = f"{sys.executable} -SE {SCRIPTS / 'turn_undo/hook.py'} <<<'{event}'; echo agent >> garden/plan.py"
    calls = [subprocess.Popen(["bash", "-c", script], cwd=top, env=garden.env) for _ in range(6)]
    assert [c.wait(60) for c in calls] == [0] * 6
    garden.hook("Stop", cwd=top)
    garden.undo()
    assert garden.read("plan.py") == "plan 1\n"


def test_work_after_the_end_is_a_turn_of_its_own(yard):
    top, garden, *_ = yard
    garden.hook("UserPromptSubmit", cwd=top)
    garden.tool("rm garden/plan.py", cwd=top)
    garden.write("plan.py", "one\n")
    garden.hook("Stop", cwd=top)
    garden.write("mine.txt", "mine\n")
    garden.tool("echo late > garden/late.txt", cwd=top, agent_id="helper")
    garden.write("late.txt", "late\n")
    garden.write("notes.txt", "mine too\n")
    garden.hook("UserPromptSubmit", key="p2", cwd=top)
    plan = json.loads(everywhere(garden, top, "turn", "--json").stdout)
    [folder] = plan["folders"]
    assert [e["path"] for e in folder["remove"]] == ["late.txt"] and any("next message" in n for n in folder["notes"])
    garden.undo("1")
    assert garden.read("plan.py") == "plan 1\n" and garden.read("mine.txt") == "mine\n"


def test_file_in_no_repository_is_said_once(yard, tmp_path):
    top, garden, *_ = yard
    garden.env["TMPDIR"] = "/nowhere"
    write = dict(cwd=top, tool_name="Write", tool_input={"file_path": "/srv/loose/a.txt"})
    assert "/srv/loose can't be taken back: it is in no Git working folder" in garden.hook("PreToolUse", **write)
    assert garden.hook("PreToolUse", **write) == ""


def test_folder_that_is_gone(yard):
    top, garden, shed, _ = yard
    garden.hook("UserPromptSubmit", cwd=top)
    garden.tool("rm -rf shed; rm garden/plan.py", cwd=top)
    shutil.rmtree(shed.top)
    (garden.top / "plan.py").unlink()
    assert "does not exist" in garden.hook("Stop", cwd=top)
    done = everywhere(garden, top, "turn")
    assert done.returncode == 5 and f"--except {shed.top}" in done.stderr
    code = json.loads(everywhere(garden, top, "turn", "--except", "shed", "--json").stdout)["confirm"]
    assert everywhere(garden, top, "turn", "--except", "shed", "--confirm", code).returncode == 0
    assert garden.read("plan.py") == "plan 1\n"


@pytest.mark.parametrize("text", ["", "[1]", "{}", '{"session_id": "s"}', "nonsense",
                                  '{"session_id":"s","hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":null}'])
def test_odd_events_are_ignored(garden, text):
    done = subprocess.run([sys.executable, "-SE", str(SCRIPTS / "turn_undo/hook.py")], input=text, env=garden.env,
                          cwd=garden.top.parent, capture_output=True, text=True)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


# --- failures ---

@pytest.fixture
def inside(garden, monkeypatch):
    """The module itself on the garden, to make single steps fail."""
    for name, value in garden.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(garden.top)
    return garden


def boom(*_a, **_k):
    raise OSError(28, "No space left on device")


@pytest.mark.parametrize("owner, name", [
    (undo.Exchange, "ready"), (undo.IndexLock, "finish"), (undo.IndexLock, "prepare"), (undo.Store, "save")])
def test_failure_puts_everything_back(inside, monkeypatch, capsys, owner, name):
    inside.write("notes.txt", "mine\n")
    inside.turn("rm plan.py; rm lib/seed.py; echo x > lib2; echo more >> notes.txt; git add -A")
    before, code = inside.picture(), inside.preview()["confirm"]
    handlers = [signal.getsignal(n) for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)]
    monkeypatch.setattr(owner, name, boom)
    assert undo.main(["turn", "--confirm", code]) == 1
    assert "No space left" in capsys.readouterr().err
    assert handlers == [signal.getsignal(n) for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)]
    assert inside.picture() == before and not list((inside.top / ".git").glob("index*lock"))


def test_file_changed_in_the_last_moment_is_kept(inside, monkeypatch, capsys):
    inside.turn("echo agent > plan.py; echo agent > notes.txt; echo n > zz.txt")
    code, ready = inside.preview()["confirm"], undo.Exchange.ready

    def late(self):
        ready(self)
        inside.write("zz.txt", "written by a running program\n")

    monkeypatch.setattr(undo.Exchange, "ready", late)
    assert undo.main(["turn", "--confirm", code]) == 5
    assert "zz.txt changed during the undo" in capsys.readouterr().err
    assert inside.read("zz.txt") == "written by a running program\n" and inside.read("plan.py") == "agent\n"


def test_damaged_content_is_refused(garden):
    garden.write("mine.txt", "mine\n")
    garden.turn("rm mine.txt")
    for blob in garden.store.glob("*/blobs/*/*"):
        blob.write_bytes(b"")
    before = garden.picture()
    done = garden.run("turn", "--confirm", garden.preview()["confirm"])
    assert done.returncode == 5 and garden.picture() == before


def test_git_told_not_to_watch_a_file(garden):
    garden.git("update-index", "--assume-unchanged", "plan.py")
    garden.write("plan.py", "local only\n")
    garden.hook("UserPromptSubmit")
    garden.git("rm", "-q", "--cached", "plan.py")
    garden.hook("Stop")
    before = garden.picture()
    done = garden.run("turn", "--confirm", garden.preview().get("confirm"))
    assert garden.read("plan.py") == "local only\n", done.stdout + done.stderr
    assert done.returncode in (0, 5) and (done.returncode == 0 or garden.picture() == before)


def hanging_git(folder, tmp_path, *tops) -> Path:
    """A Git that never answers in some folders, and notes each time it is asked there. Sets the real time limit."""
    real, fake = shutil.which("git"), tmp_path / "bin/git"
    fake.parent.mkdir()
    cases = "|".join(f"*{t.top}*" for t in tops)
    fake.write_text(f'#!/bin/sh\ncase "$*" in {cases}) echo >> {tmp_path}/asked; exec sleep 300;; esac\nexec {real} "$@"\n')
    fake.chmod(0o755)
    folder.env["PATH"] = f"{fake.parent}:{folder.env['PATH']}"
    folder.env.pop("AGENTOPS_UNDO_LIMIT")
    return tmp_path / "asked"


def cut_off(call, *args, **more) -> str:
    """What waits here would wait for minutes; how long exactly it takes depends on the machine's load."""
    began = time.monotonic()
    said = call(*args, **more)
    assert time.monotonic() - began < 60
    return said


def test_the_limit_is_two_seconds():
    touch = undo.touch
    assert touch.LIMIT == 2 and touch.SEARCH < touch.SOFT < touch.HARD <= 1.75


def test_git_that_hangs_is_cut_off_and_said(yard, tmp_path):
    top, garden, shed, barn = yard
    path = garden.env["PATH"]
    asked = hanging_git(garden, tmp_path, shed)
    garden.hook("UserPromptSubmit", cwd=top)
    cut_off(garden.tool, "touch garden/x shed/x 'my barn/x'", cwd=top)
    times = asked.read_text()
    garden.tool("touch garden/y shed/y", cwd=top)
    assert asked.read_text() == times  # not tried again in this turn
    for folder in (garden, shed, barn):
        folder.write("x", "")
    garden.hook("Stop", cwd=top)
    assert f"an earlier turn was not saved in time: {shed.top}: can't be taken back there" in \
        garden.hook("UserPromptSubmit", key="p2", cwd=top)
    assert "no longer saved in this session" in cut_off(garden.tool, "touch shed/z", key="p2", cwd=top)
    garden.hook("Stop", key="p2", cwd=top)
    assert "not saved in time" in garden.hook("UserPromptSubmit", key="p3", cwd=top, tool=0)
    times = asked.read_text()
    garden.tool("touch shed/z", key="p3", cwd=top)
    assert asked.read_text() == times
    assert garden.hook("UserPromptSubmit", key="p4", cwd=top, tool=0) == ""
    garden.env["PATH"] = path
    preview = everywhere(garden, top, "turn", "ana-sess:1").stdout
    assert f"Could not be saved, so not covered: {shed.top}" in preview and "Not saved in time" in preview
    code = json.loads(everywhere(garden, top, "turn", "ana-sess:1", "--json").stdout)["confirm"]
    assert everywhere(garden, top, "turn", "ana-sess:1", "--confirm", code).returncode == 0
    assert not (garden.top / "x").exists() and not (barn.top / "x").exists() and (shed.top / "x").exists()
    done = shed.run("turn")
    assert done.returncode == 3 and "no turn could be saved in this folder" in done.stderr


def test_many_repositories_that_hang_stay_within_the_limit(tmp_path):
    folders = [Folder(tmp_path, f"r{n}").start() for n in range(20)]
    hanging_git(folders[0], tmp_path, *folders)
    folders[0].hook("UserPromptSubmit", cwd=tmp_path, tool=0)
    cut_off(folders[0].tool, "rm r*/plan.py", cwd=tmp_path)
    assert "and 17 more: can't be taken back there" in folders[0].hook("UserPromptSubmit", key="p2", cwd=tmp_path, tool=0)


def test_session_lock_that_is_held(yard):
    import fcntl
    top, garden, *_ = yard
    garden.hook("UserPromptSubmit", cwd=top, tool=0)
    [lock] = garden.store.glob("sessions/*.lock")
    garden.env.pop("AGENTOPS_UNDO_LIMIT")
    with open(lock) as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert cut_off(garden.tool, "rm garden/plan.py", cwd=top) == ""
        assert cut_off(garden.tool, "rm garden/plan.py", cwd=top) == ""
        (garden.top / "plan.py").unlink()
        cut_off(garden.hook, "Stop", cwd=top)
        assert "took too long" in cut_off(garden.hook, "UserPromptSubmit", key="p2", cwd=top, tool=0)
    assert f"{garden.top}: can't be taken back there" in garden.hook("UserPromptSubmit", key="p3", cwd=top, tool=0)
    assert "could be saved" in garden.run("turn").stderr


@pytest.mark.parametrize("command", ["ls /nix/store/*/*/*/zzz* /usr/*/*/*/*/zzz* /proc/*/*/*/zzz*; make", "rm x " * 40_000,
                                     "$A" * 90_000, "a=b " * 45_000, "'" * 199_999, "rm " + "*/" * 60_000],
                         ids=["patterns", "words", "variables", "settings", "quotes", "stars"])
def test_a_long_search_is_cut_off_and_said(garden, command):
    garden.hook("UserPromptSubmit")
    cut_off(garden.tool, command)
    garden.hook("Stop")
    told = garden.hook("UserPromptSubmit", key="p2")
    if told:
        assert "1 command(s) could not be looked through" in told
        assert any("could not be looked through" in n for n in garden.preview("1")["notes"])


def test_end_that_was_not_saved_is_saved_with_the_next_prompt(garden, tmp_path):
    path = garden.env["PATH"]
    garden.hook("UserPromptSubmit")
    garden.write("plan.py", "agent\n")
    hanging_git(garden, tmp_path, garden)
    cut_off(garden.hook, "Stop")
    garden.env["PATH"] = path
    assert "the end was saved later or not at all" in garden.hook("UserPromptSubmit", key="p2")
    assert any("next message" in n for n in garden.preview("1")["notes"])


# --- several sessions in one folder ---

def test_a_session_that_only_reads_does_not_count(garden):
    garden.hook("UserPromptSubmit", "two", tool=0)
    garden.tool("git status && cat plan.py | grep plan && rg -n seed lib", "two")
    garden.turn("echo one > plan.py")
    garden.tool("git log --oneline -5 | head -3", "two")
    garden.undo()
    assert garden.read("plan.py") == "plan 1\n"


def test_only_what_changed_while_the_other_worked_is_blocked(garden):
    garden.hook("UserPromptSubmit", "one")
    garden.write("plan.py", "one\n")
    garden.hook("UserPromptSubmit", "two")
    garden.write("notes.txt", "two\n")
    garden.write("both.txt", "?\n")
    garden.hook("Stop", "two")
    garden.write("lib/seed.py", "one\n")
    garden.hook("Stop", "one")
    plan = garden.preview("--session", "one")
    assert {e["path"] for e in plan["stops"]} == {"notes.txt", "both.txt"}
    garden.undo("--session", "one", "--except", "notes.txt", "--except", "both.txt")
    assert garden.read("plan.py") == "plan 1\n" and garden.read("lib/seed.py") == "seed\n" and garden.read("notes.txt") == "two\n"


def test_a_missing_end_counts_as_still_open(garden, tmp_path):
    garden.hook("UserPromptSubmit", "crashed")
    garden.turn("echo one > plan.py")
    assert garden.run("turn").returncode == 5
    garden.hook("Stop", "crashed")
    garden.turn("echo one > notes.txt", key="p2")
    garden.undo()
    path = garden.env["PATH"]
    garden.hook("UserPromptSubmit", "failed")
    hanging_git(garden, tmp_path, garden)
    garden.hook("Stop", "failed")
    garden.env["PATH"] = path
    garden.turn("echo one > notes.txt", key="p3")
    assert garden.run("turn").returncode == 5


def stop(folder, session, *tasks, event="Stop", helpers=(), **more) -> str:
    """Claude Code's Stop or SubagentStop with the work that is still in flight."""
    return folder.hook(event, session, stop_hook_active=False, last_assistant_message="Started.", permission_mode="default",
                       session_crons=[], background_tasks=[
                           {"id": f"b{n}", "type": "shell", "status": "running", "description": "Wait, then write", "command": c}
                           for n, c in enumerate(tasks)] + [
                           {"id": h, "type": "subagent", "status": "running", "description": "x", "agent_type": "Explore"} for h in helpers],
                       **more)


SLOW = "sleep 25; echo two > notes.txt"


def blocked(folder, session="one") -> set:
    return {e["path"] for e in folder.preview("--session", session)["stops"]}


def test_background_command_that_outlives_its_turn_counts_as_open(garden):
    garden.hook("UserPromptSubmit", "two", tool=0)
    garden.hook("PreToolUse", "two", tool_name="Bash", tool_input={"command": SLOW, "run_in_background": True})
    stop(garden, "two", SLOW)
    garden.hook("UserPromptSubmit", "one")
    garden.write("plan.py", "one\n")
    garden.write("notes.txt", "two\n")
    garden.hook("Stop", "one")
    assert blocked(garden) == {"plan.py", "notes.txt"}
    assert garden.run("turn", "--session", "one").returncode == 5 and garden.read("notes.txt") == "two\n"
    stop(garden, "two")  # the agent was told that it ended
    garden.turn("echo again > plan.py", "one", "p2")
    garden.undo("--session", "one")
    assert garden.read("plan.py") == "one\n" and garden.read("notes.txt") == "two\n"


def test_background_command_without_a_list(garden):
    garden.hook("UserPromptSubmit", "two", tool=0)
    garden.hook("PreToolUse", "two", tool_name="Bash", tool_input={"command": SLOW, "run_in_background": True})
    garden.hook("StopFailure", "two")
    garden.turn("echo two > notes.txt", "one")
    assert blocked(garden) == {"notes.txt"}


def test_subagent_that_outlives_the_turn_counts_as_open(garden):
    helper = {"agent_id": "a5b4", "agent_type": "general-purpose"}
    garden.hook("UserPromptSubmit", "two")
    garden.hook("SubagentStart", "two", **helper)
    stop(garden, "two", helpers=["a5b4"])
    garden.turn("echo two > notes.txt", "one")
    assert blocked(garden) == {"notes.txt"}
    stop(garden, "two", event="SubagentStop", helpers=["a5b4"], **helper)  # which still lists itself
    garden.turn("echo one > plan.py", "one", "p2")
    assert blocked(garden) == set()


def test_two_subagents_and_a_new_prompt(garden):
    garden.hook("UserPromptSubmit", "two")
    for agent in ("a", "b"):
        garden.hook("SubagentStart", "two", agent_id=agent, agent_type="Explore")
    stop(garden, "two", helpers=["a", "b"])
    stop(garden, "two", event="SubagentStop", helpers=["a", "b"], agent_id="a", agent_type="Explore")
    garden.hook("UserPromptSubmit", "two", "p2", tool=0)
    stop(garden, "two", helpers=["b"])
    garden.turn("echo two > notes.txt", "one")
    assert blocked(garden) == {"notes.txt"}


def test_background_command_that_only_reads_does_not_count(garden):
    garden.hook("UserPromptSubmit", "two")
    stop(garden, "two", "tail -f /var/log/syslog")
    garden.turn("echo one > plan.py", "one")
    assert blocked(garden) == set()


def test_words_hidden_by_comments_are_not_reading(garden):
    garden.hook("UserPromptSubmit", "one")
    garden.write("plan.py", "one\n")
    garden.hook("UserPromptSubmit", "two", tool=0)
    garden.tool("git status # what's new\nrm notes.txt # it's old", "two")
    (garden.top / "notes.txt").unlink()
    garden.hook("Stop", "two")
    garden.hook("Stop", "one")
    assert blocked(garden) == {"notes.txt"}


def test_every_word_of_a_long_command_is_looked_at(yard):
    top, garden, *_ = yard
    garden.hook("UserPromptSubmit", cwd=top, tool=0)
    garden.tool("rm " + " ".join(f"x{n}" for n in range(3500)) + " garden/plan.py", cwd=top)
    (garden.top / "plan.py").unlink()
    garden.hook("Stop", cwd=top)
    garden.undo()
    assert garden.read("plan.py") == "plan 1\n"


def edit(folder, name, text, session="one", key="p1", tool="Write", done=True, **given) -> None:
    """A call of a file tool: the event, what the tool does, and the event after it, which only a call that worked has."""
    edit.count += 1
    call = {"tool_name": tool, "tool_use_id": f"toolu_{edit.count}",
            "tool_input": {"file_path": str(folder.top / name), **(given or {"content": text})}}
    folder.hook("PreToolUse", session, key, **call)
    if done:
        folder.write(name, text)
        folder.hook("PostToolUse", session, key, tool_response={}, **call)


edit.count = 0


@pytest.fixture
def busy(garden):
    """Another session's turn is open in the folder all the time."""
    garden.hook("UserPromptSubmit", "two")
    garden.hook("UserPromptSubmit", "one", tool=0)
    return garden


def test_own_edits_are_taken_back_whoever_else_is_there(busy):
    before = busy.picture()["files"]
    edit(busy, "plan.py", "plan 2\n", tool="Edit", old_string="1", new_string="2")
    edit(busy, "plan.py", "plan 2\nmore\nmore\n", tool="MultiEdit",
         edits=[{"old_string": "plan 2", "new_string": "plan 2\nx\nx"}, {"old_string": "x", "new_string": "more", "replace_all": True}])
    edit(busy, "lib/new.py", "new\n")
    edit(busy, "notes.txt", "", tool="Edit", old_string="notes 1", new_string="")
    busy.hook("Stop", "one")
    busy.undo("--session", "one")
    assert busy.picture()["files"] == before


def test_edit_that_was_refused_proves_nothing(busy):
    """Claude Code reports nothing more about a refused call; here the other session makes the same change."""
    given = {"old_string": "plan 1", "new_string": "plan 2"}
    edit(busy, "plan.py", "plan 2\n", tool="Edit", done=False, **given)
    edit(busy, "plan.py", "plan 2\n", "two", tool="Edit", **given)
    busy.hook("Stop", "one")
    assert blocked(busy) == {"plan.py"}


def test_refused_edit_does_not_spoil_the_others(busy):
    edit(busy, "plan.py", "denied\n", done=False)
    edit(busy, "plan.py", "allowed\n")
    edit(busy, "plan.py", "denied\n", done=False)
    busy.hook("Stop", "one")
    assert blocked(busy) == set()


def test_only_the_last_edit_counts_as_the_end(busy):
    edit(busy, "plan.py", "one\n")
    edit(busy, "plan.py", "one again\n")
    edit(busy, "plan.py", "one\n", "two")
    busy.hook("Stop", "one")
    assert blocked(busy) == {"plan.py"}


def through_a_link(g):
    (g.top / "way.py").symlink_to("plan.py")
    edit(g, "way.py", "one\n", done=False)
    (g.top / "way.py").unlink()  # a tool that puts a file in the place of the link
    g.write("way.py", "one\n")


@pytest.mark.parametrize("before, happens, held", [
    ("x=1\n", lambda g: (edit(g, "m.py", "x=2\n"), g.write("m.py", "x = 2\n")), "m.py"),  # a formatter after the edit
    ("a\r\nb\n", lambda g: (edit(g, "m.py", "c\r\nb\n", tool="Edit", old_string="a", new_string="c")), "m.py"),  # mixed line ends
    ("caf\u00e9 1\n".encode("latin-1"),
     lambda g: edit(g, "m.py", "caf\u00e9 2\n".encode("latin-1"), tool="Edit", old_string="1", new_string="2"), "m.py"),
    ("a 1\n".encode("utf-16"), lambda g: edit(g, "m.py", "a 2\n".encode("utf-16"), tool="Edit", old_string="1", new_string="2"), "m.py"),
    ("x\n", through_a_link, "way.py"),
    ("x\n", lambda g: (edit(g, "m.py", "y\n"), g.sh("mv m.py n.py")), "n.py")],
    ids=["formatter", "line ends", "latin-1", "utf-16", "link", "rename"])
def test_a_wrong_guess_about_an_edit_holds_the_file_back(garden, before, happens, held):
    garden.write("m.py", before)
    garden.hook("UserPromptSubmit", "two")
    garden.hook("UserPromptSubmit", "one")
    happens(garden)
    garden.hook("Stop", "one")
    assert held in blocked(garden)


@pytest.mark.parametrize("mine", [True, False])
def test_unsaved_turn_holds_back_what_changed_meanwhile(garden, mine):
    """Of another session, or a later one of this session whose own end is missing."""
    garden.hook("UserPromptSubmit", "one")
    garden.write("plan.py", "one\n")
    garden.hook("UserPromptSubmit", "three")  # a save point between
    garden.hook("Stop", "three")
    undo_store(garden, garden).joinpath("missed").mkdir()
    (undo_store(garden, garden) / "missed/1.json").write_text(
        json.dumps({"time": time.time(), "session": "one" if mine else "two", "kind": "blind"}))
    garden.write("notes.txt", "?\n")
    if not mine:
        garden.hook("Stop", "one")
    assert blocked(garden) == {"notes.txt"}


@pytest.mark.parametrize("late, after", [
    (lambda g: g.write("plan.py", "two\n"), False), (lambda g: g.write("plan.py", "two\n"), True),
    (lambda g: (g.top / "plan.py").chmod(0o755), True), (lambda g: g.git("add", "plan.py"), True)])
def test_a_gap_between_own_edits_holds_the_file_back(busy, late, after):
    edit(busy, "plan.py", "one\n")
    if not after:
        late(busy)
    edit(busy, "plan.py", "one again\n")
    if after:
        late(busy)
    busy.hook("Stop", "one")
    assert blocked(busy) == {"plan.py"}


def test_edit_of_what_a_shell_command_wrote(busy):
    edit(busy, "plan.py", "one\n")
    busy.tool("make", "one")
    busy.write("notes.txt", "by make\n")
    edit(busy, "notes.txt", "one\n")
    busy.hook("Stop", "one")
    assert blocked(busy) == {"notes.txt"}


def replay(folder, name: str, *sessions: str, first=0, last=None) -> None:
    """Events that Claude Code 2.1.358 sent, from a folder above the repository. The recording's sessions get these names."""
    names: dict[str, str] = {}
    raw = (Path(__file__).parent / f"fixtures/undo_events/{name}.jsonl").read_text().replace("YARD", str(folder.top.parent))
    for number, line in enumerate(raw.splitlines()):
        event = json.loads(line)
        kind, key, session = event.pop("hook_event_name"), event.pop("prompt_id", ""), event.pop("session_id")
        session = names.setdefault(session, sessions[min(len(names), len(sessions) - 1)])
        if number >= first and (last is None or number < last):
            folder.hook(kind, session, key, folder.top.parent, **({"tool": 0} if kind == "UserPromptSubmit" else {}), **event)


def test_recorded_edit_that_was_refused(garden):
    replay(garden, "EDDENY", "one", last=5)
    garden.hook("UserPromptSubmit", "two", tool=0)
    edit(garden, "plan.py", "plan 2\n", "two", tool="Edit", old_string="plan 1", new_string="plan 2")
    replay(garden, "EDDENY", "one", first=5)
    assert blocked(garden) == {"plan.py"}


def test_recorded_clear_does_not_end_background_work(garden):
    replay(garden, "CLEAR", "two", "three")
    garden.turn("echo two > notes.txt", "one")
    assert blocked(garden) == {"notes.txt"}


@pytest.mark.parametrize("reason, ended", [("other", True), ("prompt_input_exit", True), ("clear", False), ("resume", False),
                                           ("logout", False), ("", False)])
def test_reasons_that_end_background_work(garden, reason, ended):
    replay(garden, "BGLONGterm", "two", last=4)
    garden.hook("SessionEnd", "two", reason=reason)
    garden.turn("echo two > notes.txt", "one")
    assert blocked(garden) == (set() if ended else {"notes.txt"})


@pytest.mark.parametrize("name, ended", [
    ("BGSH", True), ("BGAG", True), ("FGAGintnext", True), ("BGAGSLOWintnext", True), ("BGLONGterm", True), ("BGAGSLOWterm", True),
    ("FGAGkill", False)])  # a killed session says nothing any more
def test_recorded_sessions_are_closed_when_they_end(garden, name, ended):
    replay(garden, name, "two")
    garden.turn("echo one > plan.py", "one")
    assert blocked(garden) == (set() if ended else {"plan.py"})


@pytest.mark.parametrize("name, lines, busy", [("BGSH", 4, True), ("BGAG", 6, True), ("BGAG", 7, False), ("BGAG", 9, False),
                                               ("BGAGSLOWintnext", 7, True), ("BGAGSLOWintnext", 8, False)])
def test_recorded_sessions_while_they_run(garden, name, lines, busy):
    replay(garden, name, "two", last=lines)
    garden.turn("echo one > plan.py", "one")
    assert blocked(garden) == ({"plan.py"} if busy else set())


# 50 and 104 are histories in which a refused edit was once taken for the session's own.
@pytest.mark.parametrize("seed", [*range(int(os.environ.get("UNDO_HISTORIES", "6"))), 50, 104])
def test_random_histories(tmp_path, seed):
    """No undo takes back what another session wrote. `python undo_histories.py` runs more and counts what is held back."""
    from undo_histories import history
    rows = history(seed, tmp_path.resolve(), seed % 4 == 3, edits=.6)
    assert not [row for row in rows if row[1]]


def test_other_session_that_went_on_after_its_first_stop(garden):
    garden.hook("UserPromptSubmit", "one")
    garden.turn("echo two > notes.txt", "two")
    garden.write("notes.txt", "two again\n")
    garden.write("late.txt", "two\n")
    garden.tool("make", "two")
    garden.hook("Stop", "two", stop_hook_active=True)
    garden.hook("Stop", "one")
    assert {e["path"] for e in garden.preview("--session", "one")["stops"]} == {"notes.txt", "late.txt"}


@pytest.mark.parametrize("command, reads", [
    ("cat a b", True), ("ls -la | head -3", True), ("git -C lib log -3 && git status", True), ("git diff main..x@y -- a.py,b", True),
    ("rg x 2>/dev/null; ls lib 2>/dev/null | wc -l", True),
    ("sed -n '10,20p' a b", True), ("sed -n 5p a", True), ("sed -n '5,$p' a", True), ("rg -n 'a|b > $(rm x)' lib", True),
    ("rg -'-pre' x y", False), ("rg '--pre=x' y", False), ("git log --format='%h # %s'", True), ("cat a'b'c; rm x", False),
    ("sed -n '1w x' a", False), ("sed -n 1p a -i", False), ("sed '5d' a", False), ("sed -n '1p;w x' a", False), ("sed -n 5p '-i' a", False),
    ("cat 'a\nrm b'", False), ("ls 2>/dev/nullx", False), ("ls 2>/dev/null x > y", False), ("ls ;; rm a", False), ("cat 'a''", False), ("ls || rm a", False), ("ls |& rm a", False), ("ls &&", False), ("ls\n", False), ("cat a*", False),
    ("git status # what's new\nrm notes.txt # it's old", False), ("ls {a,b}", False), ("cat 'a'", True), ("ls ~", False), ("ls\tx", False),
    ("cat a > b", False), ("cat a | tee b", False), ("cat $(rm a)", False), ("cat `rm a`", False), ("ls; rm a", False),
    ("ls\nrm a", False), ("rg --pre ./x y", False), ("git diff --output=x", False), ("git diff $X", False), ("git checkout a", False),
    ("git -c alias.log=x log", False), ("cat <(rm a)", False), ("X=1 ls", False), ("ls & rm a", False), ("find . -delete", False),
    ("cat 'a", False), ("cat <<E\nx\nE", False), ("", False), ("git diff --ext-diff", False), ("ls &> a", False), ("cat a 2>b", False),
    ("cat a >/dev/null/../b", False), ("(rm a)", False), ("cat \"$(rm a)\"", False)])
def test_what_counts_as_reading(command, reads):
    assert undo.touch.only_reads(command) is reads


# --- switching on and off ---

ENTRY = {"hooks": [{"type": "command", "command": "mine"}]}


def switch(tmp_path, *args, **env) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPTS / "undo.py"), "switch", *args], capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **env})


@pytest.fixture
def person(tmp_path, monkeypatch):
    """Throwaway settings, and somebody at a terminal who says yes."""
    from operator_todo import screen
    from turn_undo import switch as module
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(screen, "agent_session", lambda: "")
    monkeypatch.setattr(screen, "is_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _="": "y")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".codex").mkdir()
    lasting = tmp_path / "lasting agentops"
    (lasting / "scripts/turn_undo").mkdir(parents=True)
    shutil.copy(SCRIPTS / "turn_undo/hook.py", lasting / "scripts/turn_undo")
    module.lasting = str(lasting)
    return module


@pytest.mark.parametrize("text", [
    json.dumps({"model": "é", "hooks": {"Stop": [ENTRY], "PreToolUse": [ENTRY, ENTRY]}, "z": [1]}, indent=2, ensure_ascii=False),
    json.dumps({"a": 1, "hooks": {"Stop": [ENTRY, ENTRY]}}), "{}", "{ }\n", '{"hooks": {\n}}', '{\n  "hooks": {\n    "Stop": [\n    ],\n    "SubagentStop": [\n\n]\n  }\n}', '{"hooks": {}}', '{"hooks":\n{ "Stop" : [ ] } , "b":2.50}',
    json.dumps({"hooks": {"Stop": [ENTRY], "Other": []}}, indent="\t").replace("\n", "\r\n"), '\n {"x": "\\u00e9 \\" hooks"}\n\n'])
def test_switch_there_and_back_is_byte_exact(person, tmp_path, text):
    files = [tmp_path / ".claude/settings.json", tmp_path / ".codex/hooks.json"]
    for file in files:
        file.write_bytes(text.encode())
        file.chmod(0o640)
    assert undo.main(["switch", "on", "--checkout", person.lasting]) == 0
    for file, count in zip(files, (9, 6)):
        after, before = json.loads(file.read_bytes()), json.loads(text)
        ours = {e: g[-1] for e, g in after["hooks"].items() if g and person.own(g[-1])}
        assert len(ours) == count and stat.S_IMODE(file.stat().st_mode) == 0o640
        for event, groups in before.get("hooks", {}).items():
            assert after["hooks"][event][:len(groups)] == groups
    assert undo.main(["switch", "check", "--checkout", person.lasting]) == 0
    changed = [f.read_bytes() for f in files]
    assert undo.main(["switch", "on", "--checkout", person.lasting]) == 0 and [f.read_bytes() for f in files] == changed
    copies = sorted((tmp_path / ".local/state/agentops/settings-copies").iterdir())
    assert len(copies) == 2 and all(c.read_bytes() == text.encode() and stat.S_IMODE(c.stat().st_mode) == 0o600 for c in copies)
    assert undo.main(["switch", "off"]) == 0 and [f.read_bytes() for f in files] == [text.encode()] * 2
    assert undo.main(["switch", "check", "--checkout", person.lasting]) == 10


def test_switch_off_after_other_changes(person, tmp_path):
    file = tmp_path / ".claude/settings.json"
    file.write_text(json.dumps({"hooks": {"Stop": [ENTRY]}}, indent=2))
    undo.main(["switch", "on", "--tool", "claude", "--checkout", person.lasting])
    data = json.loads(file.read_text())
    data["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "later"}]})
    file.write_text(json.dumps(data))  # another program wrote it anew
    assert undo.main(["switch", "off", "--tool", "claude"]) == 0
    hooks = json.loads(file.read_text())["hooks"]
    assert [g["hooks"][0]["command"] for g in hooks["Stop"]] == ["mine", "later"] and not any(v for k, v in hooks.items() if k != "Stop")


@pytest.mark.parametrize("raw", [b"", b"{", b'{"a": 1,}', b"// c\n{}", b"[]", b'{"hooks": []}', b'{"hooks": {"Stop": {}}}', b"\xff{}",
                                 b"\xef\xbb\xbf{}", b'{"a": 1, "a": 2}', b'{"hooks": null}'])
def test_switch_refuses_what_it_cannot_read(person, tmp_path, capsys, raw):
    good, bad = tmp_path / ".claude/settings.json", tmp_path / ".codex/hooks.json"
    good.write_text("{}")
    bad.write_bytes(raw)
    assert undo.main(["switch", "on", "--checkout", person.lasting]) == 1
    assert "hooks.json" in capsys.readouterr().err and good.read_text() == "{}" and bad.read_bytes() == raw


def test_switch_needs_a_person_and_a_dry_run_changes_nothing(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text('{"secret": "s3"}')
    checkout = str(SCRIPTS.parent)
    done = switch(tmp_path, "on", "--dry-run", "--checkout", checkout)
    assert done.returncode == 0 and done.stdout.count("\n  + ") == 9 and "s3" not in done.stdout and "Codex: not set up here" in done.stdout
    said = switch(tmp_path, "on", "--checkout", checkout).stderr
    assert "terminal" in said or "the process" in said  # an agent may be running this test
    assert "marked as an agent's" in switch(tmp_path, "on", "--checkout", checkout, CLAUDECODE="1").stderr
    assert switch(tmp_path, "check", "--checkout", checkout).returncode == 10
    assert [p.name for p in tmp_path.rglob("*")] == [".claude", "settings.json"]
    assert "lasting" in switch(tmp_path, "on", "--checkout", str(tmp_path)).stderr


def test_switch_that_was_killed_leaves_nothing_for_long(person, tmp_path, monkeypatch):
    file = tmp_path / ".claude/settings.json"
    file.write_text('{"a": 1}')
    file.chmod(0o640)
    args = ["switch", "on", "--tool", "claude", "--checkout", person.lasting]
    child = os.fork()
    if not child:
        monkeypatch.setattr(person.os, "replace", lambda *_: os.kill(os.getpid(), signal.SIGKILL))
        undo.main(args)
        os._exit(0)
    assert os.WIFSIGNALED(os.waitpid(child, 0)[1])
    [left] = [p for p in file.parent.iterdir() if p != file]
    assert stat.S_IMODE(left.stat().st_mode) == 0o640 and file.read_text() == '{"a": 1}'
    assert undo.main(args) == 0 and list(file.parent.iterdir()) == [file]


def test_switch_keeps_a_link_and_notices_another_writer(person, tmp_path, monkeypatch):
    real, link = tmp_path / "dotfiles.json", tmp_path / ".claude/settings.json"
    real.write_text("{}")
    link.symlink_to(real)
    args = ["switch", "on", "--tool", "claude", "--checkout", person.lasting]
    monkeypatch.setattr("builtins.input", lambda _="": real.write_text('{"new": 1}') and "y")
    assert undo.main(args) == 1 and real.read_text() == '{"new": 1}'
    monkeypatch.setattr("builtins.input", lambda _="": "y")
    assert undo.main(args) == 0 and link.is_symlink() and "turn_undo" in real.read_text()


def test_switched_on_hooks_work(person, garden, tmp_path):
    file = tmp_path / ".claude/settings.json"
    undo.main(["switch", "on", "--tool", "claude", "--checkout", str(SCRIPTS.parent)])
    [command] = {h["command"] for groups in json.loads(file.read_text())["hooks"].values() for g in groups for h in g["hooks"]}
    for event, more in (("UserPromptSubmit", {}), ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "rm plan.py"}}), ("Stop", {})):
        subprocess.run(["sh", "-c", command], env=garden.env, check=True, text=True,
                       input=json.dumps({"hook_event_name": event, "session_id": "s", "cwd": str(garden.top), **more}))
    assert json.loads(garden.run("list", "--json").stdout)["turns"][0]["end_recorded"]


def test_the_reviewed_action_is_valid():
    done = subprocess.run([sys.executable, str(SCRIPTS / "todo.py"), "check-actions", str(SCRIPTS.parent / ".agentops/todo-actions.toml")],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_old_save_points_go_and_undos_stay_longer(inside, monkeypatch):
    inside.write("mine.txt", "only in the store\n")
    inside.turn("echo agent > plan.py; rm mine.txt")
    receipt = inside.undo()
    store = undo.Store(str(inside.top))
    store.prune(time.time() + 8 * 86400)
    assert [s["kind"] for s in store.saves()] == ["undo", "undone"]
    inside.undo(str(receipt["undo"]))
    assert inside.read("plan.py") == "agent\n"
    store.prune(time.time() + 31 * 86400)
    assert not store.saves() and not list(store.dir.glob("blobs/*/*")) and not list(store.dir.glob("states/*"))


def test_hard_link_and_unreadable_folder(garden, tmp_path):
    os.link(garden.top / "plan.py", tmp_path / "twin")
    garden.write("closed/mine.txt", "mine\n")
    os.chmod(garden.top / "closed", 0)
    try:
        garden.hook("UserPromptSubmit")
        os.chmod(garden.top / "closed", 0o755)
        garden.sh("echo agent > plan.py")
        garden.hook("Stop")
        plan = garden.preview()
        assert any("hard link" in n for n in plan["notes"]) and not plan["remove"]
        garden.undo()
    finally:
        os.chmod(garden.top / "closed", 0o755)
    assert garden.read("closed/mine.txt") == "mine\n"
    assert garden.read("plan.py") == "plan 1\n" and (tmp_path / "twin").read_text() == "agent\n"


def test_empty_folder_from_before_stays(garden):
    (garden.top / "out/inner").mkdir(parents=True)
    (garden.top / "lib/empty").mkdir()
    garden.turn("echo x > out/inner/f; echo x > lib/empty/f; mkdir -p made/here; echo x > made/here/f")
    garden.undo()
    assert (garden.top / "out/inner").is_dir() and (garden.top / "lib/empty").is_dir()
    assert not (garden.top / "made").exists()


# --- cut off at every step ---

def stepped(garden, code, step, how) -> tuple[int, str, str]:
    """Run the undo in a child that is killed, interrupted or out of space at its nth line of work."""
    script = f"""
import errno, os, signal, sys
import undo
step, how, seen = {step}, {how!r}, 0
BUSY = ("apply", "prepare", "ready", "swap", "_check", "finish", "tidy", "close", "save", "clear", "clear_stages",
        "write_atomic", "scan", "locked", "cut_off", "__enter__", "__exit__", "back", "put")
def trace(frame, event, arg):
    global seen
    if not frame.f_code.co_filename.endswith("undo.py") or frame.f_code.co_name not in BUSY:
        return None
    if event == "line" and trace.on:
        seen += 1
        if seen == step:
            if how == "kill":
                os.kill(os.getpid(), signal.SIGKILL)
            signal.raise_signal(signal.SIGINT)
    return trace
trace.on = False
real = undo.Job.apply
def apply(*args):
    trace.on = True
    try:
        return real(*args)
    finally:
        trace.on = False
        sys.stderr.write(f"steps={{seen}}\\n")
undo.Job.apply = apply
if how == "full":
    for name in ("write_atomic",):
        inner = getattr(undo, name)
        def full(*args, inner=inner):
            global seen
            if trace.on:
                seen += 1
                if seen >= step:
                    raise OSError(errno.ENOSPC, "No space left on device")
            return inner(*args)
        setattr(undo, name, full)
else:
    sys.settrace(trace)
sys.exit(undo.main(["turn", "--confirm", {code!r}]))
"""
    done = subprocess.run([sys.executable, "-c", script], cwd=garden.top, capture_output=True, text=True,
                          env={**garden.env, "PYTHONPATH": str(SCRIPTS)}, timeout=60)
    return done.returncode, done.stdout, done.stderr


def core(garden) -> dict:
    picture = garden.picture()
    return {k: picture[k] for k in ("files", "index", "refs")}


@pytest.mark.parametrize("how", ["kill", "interrupt", "full"])
def test_cut_off_at_every_step(garden, tmp_path, how):
    garden.write("notes.txt", "mine\n")
    before = core(garden)
    garden.turn("echo agent > plan.py; rm notes.txt; mkdir new; echo n > new/f; mv lib gone; ln -s gone lib; git add plan.py")
    after, code = core(garden), garden.preview()["confirm"]
    kept = tmp_path / "kept"
    shutil.copytree(tmp_path, kept, symlinks=True, ignore=lambda *_: ["kept"])

    def reset():
        for name in ("garden", "store"):
            shutil.rmtree(tmp_path / name)
            shutil.copytree(kept / name, tmp_path / name, symlinks=True)

    reset()
    total = 0
    step, stride = 1, 1 if how == "full" else int(os.environ.get("UNDO_STEPS", "23"))
    outcomes = set()
    while True:
        code = garden.preview()["confirm"]
        status, out, err = stepped(garden, code, step, how)
        where = f"{how} at {step}: {status} {out} {err}"
        if how == "kill" and status == -9:
            listing = garden.run("turn", "1", "--dry-run")
            if "cut off halfway" in listing.stderr:
                number = listing.stderr.split("agentops undo turn ")[1].split()[0]
                garden.undo(number)
                assert core(garden) == after, where
                outcomes.add("repaired")
            else:
                assert core(garden) in (before, after), where
                outcomes.add("whole")
            assert not (garden.top / ".git/index.lock").exists(), where
            garden.git("add", "-N", ".")
            garden.git("reset", "-q", "--mixed")
        elif status == 0:
            assert core(garden) == before and "took back turn 1" in out, where
            outcomes.add("done")
        else:
            assert core(garden) == after and "Traceback" not in err, where
            outcomes.add("untouched")
        assert not list(garden.top.glob(".agentops-undo-*")), where
        total = max(total, int(err.split("steps=")[1].split()[0]) if "steps=" in err else step)
        if step > total or (status == 0 and "steps=" in err and int(err.split("steps=")[1].split()[0]) < step):
            break
        step += stride
        reset()
    assert outcomes >= {"kill": {"repaired", "whole", "done"}, "interrupt": {"untouched", "done"},
                        "full": {"untouched", "done"}}[how], outcomes


def test_restored_file_that_is_edited_before_a_failure_is_kept(inside, monkeypatch, capsys):
    inside.turn("echo agent > plan.py; echo agent > notes.txt")
    code = inside.preview()["confirm"]

    def late(self, changes):
        with open(inside.top / "plan.py", "a") as handle:
            handle.write("typed just now\n")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(undo.IndexLock, "finish", late)
    assert undo.main(["turn", "--confirm", code]) == 1
    assert "edited meanwhile" in capsys.readouterr().err
    [kept] = inside.top.glob(".agentops-undo-*/edited-*")
    assert kept.read_text() == "plan 1\ntyped just now\n" and inside.read("plan.py") == "agent\n"
    monkeypatch.undo()
    inside.undo("--only", "notes.txt")
    assert kept.exists()


def test_folder_permissions_come_back(garden):
    garden.write("private/deep/a.txt", "a\n")
    os.chmod(garden.top / "private", 0o700)
    os.chmod(garden.top / "lib", 0o750)
    garden.turn("rm -r private lib")
    garden.undo()
    assert [stat.S_IMODE((garden.top / d).stat().st_mode) for d in ("private", "lib")] == [0o700, 0o750]


# --- what the preview says about gaps ---

@pytest.mark.parametrize("count, removed", [(1100, 200), (1300, 200)])
def test_crowded_folder_is_named_as_a_whole(garden, count, removed):
    garden.sh(f"mkdir many; for i in $(seq {count}); do echo $i > many/$i; done")
    garden.turn(f"for i in $(seq {removed}); do rm many/$i; done; echo x > plan.py")
    plan = garden.preview()
    assert [e["path"] for e in plan["not_covered"]] == ["many/"] and not plan["cannot_take_back"]
    assert "what changed inside is not known" in garden.run("turn", "--dry-run").stdout


def test_known_files_stay_covered_when_the_folder_fills_up(garden):
    garden.write("many/mine.txt", "mine\n")
    garden.turn("rm many/mine.txt; for i in $(seq 1100); do echo $i > many/$i; done")
    garden.undo()
    assert garden.read("many/mine.txt") == "mine\n"


def test_submodule_moves_are_named(garden, tmp_path):
    other = Folder(tmp_path, "tool").start()
    garden.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(other.top), "sub")
    garden.git("commit", "-qm", "sub")
    move = "cd sub; git -c user.name=a -c user.email=a@example.org commit -q --allow-empty -m x; cd ..; echo x > plan.py"
    for script in (move, move + "; git add sub"):
        garden.turn(script)
        assert ["a submodule; undo does not change which commit it is at"] == [
            e["reason"] for e in garden.preview()["cannot_take_back"]]
        garden.undo()
        assert garden.read("plan.py") == "plan 1\n"


def test_filtered_files_are_never_stored_in_clear(garden):
    garden.git("config", "filter.crypt.clean", "tr a-zA-Z b-zaB-ZA")
    garden.git("config", "filter.crypt.smudge", "tr b-zaB-ZA a-zA-Z")
    garden.write(".gitattributes", "*.enc filter=crypt\n")
    garden.write("a.enc", "MARKER\n")
    garden.git("add", "-A")
    garden.git("commit", "-qm", "enc")
    garden.write("b.enc", "MARKER two\n")
    garden.turn("echo MARKER more >> a.enc; echo MARKER > c.enc; echo x > plan.py; rm .gitattributes")
    plan = garden.preview()
    assert {e["path"] for e in plan["cannot_take_back"]} == {"a.enc", "c.enc"}
    garden.undo()
    assert b"MARKER" not in stored(garden)
    assert garden.read("a.enc") == "MARKER\nMARKER more\n" and garden.read("plan.py") == "plan 1\n"


@pytest.mark.parametrize("name", [".env-prod", ".env_local", "password.txt", "passwords", "api_key.txt", "a/.docker/config.json"])
def test_obvious_secret_names(name):
    assert undo.is_secret(name)


@pytest.mark.parametrize("name", [".env.example", "password.py", "tokens.json", "id_rsa.pub", "environment.md"])
def test_names_that_are_no_secrets(name):
    assert not undo.is_secret(name)


def test_limits_hold_for_every_folder(garden, tmp_path, monkeypatch):
    other = Folder(tmp_path, "shed").start()
    for folder in (garden, other):
        folder.write("mine.txt", "x" * 5000)
        folder.turn("echo agent > plan.py")
    monkeypatch.setenv("AGENTOPS_UNDO_HOME", str(garden.store))
    kinds = lambda f: [s["kind"] for s in undo.Store(str(f.top)).saves()]  # noqa: E731
    monkeypatch.setattr(undo, "STORE_MAX", 8000)
    undo.prune_all()
    assert kinds(garden) == [] and kinds(other) == ["turn", "end"]  # the oldest go first
    undo.prune_all(time.time() + 8 * 86400)
    assert kinds(other) == []
    undo.prune_all(time.time() + 31 * 86400)
    assert not list(garden.store.glob("*/folder.json"))


def test_store_is_private(garden):
    garden.write("mine.txt", "x\n")
    garden.turn("true")
    [folder] = [p for p in garden.store.iterdir() if (p / "folder.json").exists()]
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) & 0o077 == 0 for p in folder.glob("blobs/*/*"))
