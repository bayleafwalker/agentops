"""`agentops branches` on throwaway repositories: a bare "server" and a clone `dev/demo`.

Processes, installed files and the forge are passed in, so the machine running the tests does not
matter; `in_use`, `installed` and `ask_forge` have tests of their own.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import branches  # noqa: E402

LONG_AGO = int(time.time()) - 30 * 86400


def git(where: Path, *args: str, at: int = LONG_AGO) -> str:
    env = {**os.environ, "GIT_AUTHOR_DATE": f"{at} +0000", "GIT_COMMITTER_DATE": f"{at} +0000"}
    return subprocess.run(["git", "-C", str(where), "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
                          check=True, capture_output=True, text=True, env=env).stdout.strip()


class World:
    def __init__(self, base: Path, monkeypatch):
        self.base, self.dev = base, base / "dev"
        self.dev.mkdir()
        self.used: list[str] = []
        self.installed: list[str] = []
        self.forge: branches.Forge | Exception | None = branches.Forge(True, True, [])
        monkeypatch.setenv("XDG_STATE_HOME", str(base / "state"))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setattr(branches, "in_use", lambda: self.used)
        monkeypatch.setattr(branches, "installed", lambda root: self.installed)
        monkeypatch.setattr(branches, "ask_forge", self.ask_forge)
        self.repo = self.clone("demo")
        self.server = base / "demo.git"

    def ask_forge(self, url: str):
        if isinstance(self.forge, Exception):
            raise self.forge
        return self.forge

    def clone(self, name: str) -> Path:
        server, repo = self.base / f"{name}.git", self.dev / name
        git(self.base, "init", "-q", "--bare", "-b", "main", str(server))
        git(self.base, "init", "-q", "-b", "main", str(repo))
        (repo / ".gitignore").write_text("__pycache__/\nbuild/\n.env\n")
        self.commit(repo, "base")
        git(repo, "remote", "add", "origin", str(server))
        git(repo, "push", "-q", "-u", "origin", "main")
        return repo

    def commit(self, where: Path, name: str, text: str = "x\n", **when) -> str:
        (where / name).write_text(text)
        git(where, "add", "-A")
        git(where, "commit", "-qm", name, **when)
        return git(where, "rev-parse", "HEAD")

    def branch(self, name: str, *files: str, push: bool = False, **when) -> str:
        """A branch off main with a commit for each file; the main checkout ends on main."""
        git(self.repo, "checkout", "-q", "-b", name, "main", **when)
        for file in files:
            self.commit(self.repo, file, **when)
        tip = git(self.repo, "rev-parse", "HEAD")
        if push:
            git(self.repo, "push", "-q", "origin", name, **when)
        git(self.repo, "checkout", "-q", "main")
        return tip

    def land(self, name: str) -> None:
        git(self.repo, "merge", "-q", "--no-ff", "-m", f"merge {name}", name)
        git(self.repo, "push", "-q", "origin", "main")

    def tree(self, branch: str, *args: str) -> Path:
        path = self.dev / "demo.worktrees" / branch
        git(self.repo, "worktree", "add", "-q", *args, str(path), branch)
        self.age(path)
        return path

    def age(self, path: Path) -> None:
        for where, _, files in os.walk(path):
            for file in files:
                os.utime(os.path.join(where, file), (LONG_AGO, LONG_AGO), follow_symlinks=False)

    def pull(self, number: int, state: str, branch: str, head: str, base: str = "main") -> None:
        git(self.repo, "push", "-q", "origin", f"{head}:refs/pull/{number}/head")
        self.forge.pulls.append(dict(number=number, state=state, branch=branch, base=base))

    def report(self, *args: str, capsys) -> dict:
        self.code = branches.main(["--root", str(self.dev), "--json", *args])
        doc = json.loads(capsys.readouterr().out)
        return {r["repo"]: r for r in doc["repositories"]} | {"doc": doc}


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


@pytest.fixture
def look(world, capsys):
    return lambda *args: world.report(*args, capsys=capsys)["demo"]


def removable(report: dict) -> dict[tuple[str, str], str]:
    return {(i["kind"], Path(i["name"]).name if i["kind"] in ("worktree", "registration") else i["name"]): i["why"]
            for i in report["removable"]}


def decisions(report: dict) -> dict[str, dict]:
    return {e["what"]: e for e in report["decide"]}


# Proofs that work is in main

def test_an_ancestor_of_main_is_removable_here_and_on_the_server(world, look):
    world.branch("done", "a", push=True)
    world.land("done")
    assert removable(look()) == {("local", "done"): "in main", ("server", "done"): "in main"}


def test_the_head_of_a_merged_pull_request_and_its_earlier_commits_are_in_main(world, look):
    tip = world.branch("squashed", "a", "b")
    git(world.repo, "branch", "earlier", "squashed~1")
    world.commit(world.repo, "a", "rewritten on the way in\n")
    git(world.repo, "push", "-q", "origin", "main")
    assert not removable(look())
    world.pull(7, "merged", "squashed", tip)
    assert removable(look()) == {("local", "squashed"): "merged as pull request #7",
                                 ("local", "earlier"): "part of a merged pull request"}


def test_a_pull_request_proves_nothing_beyond_its_merged_head_or_for_another_base(world, look):
    tip = world.branch("reused", "a")
    world.pull(7, "merged", "reused", tip)
    git(world.repo, "checkout", "-q", "reused")
    world.commit(world.repo, "later")  # after the merge, on the same branch
    git(world.repo, "checkout", "-q", "main")
    stacked = world.branch("stacked", "s")
    world.pull(8, "merged", "stacked", stacked, base="reused")
    report = look()
    assert not removable(report) and set(decisions(report)) == {"reused", "stacked"}


def test_commits_with_an_equal_in_main(world, look):
    tip = world.branch("picked", "a")
    world.commit(world.repo, "other")
    git(world.repo, "cherry-pick", tip)
    world.commit(world.repo, "a", "changed again later\n")
    git(world.repo, "push", "-q", "origin", "main")
    assert removable(look()) == {("local", "picked"): "each commit has an equal in main"}


def test_work_in_a_merge_commit_is_not_overlooked(world, look):
    tip = world.branch("picked", "a")
    world.commit(world.repo, "other")
    git(world.repo, "checkout", "-q", "picked")
    git(world.repo, "merge", "-q", "--no-commit", "main")
    world.commit(world.repo, "only-in-the-merge")
    git(world.repo, "checkout", "-q", "main")
    git(world.repo, "cherry-pick", tip)
    git(world.repo, "push", "-q", "origin", "main")
    assert not removable(look())


def test_a_squash_that_merging_would_not_change(world, look):
    world.branch("squashed", "a", "b")
    git(world.repo, "merge", "-q", "--squash", "squashed")
    git(world.repo, "commit", "-qm", "both")
    git(world.repo, "push", "-q", "origin", "main")
    assert removable(look()) == {("local", "squashed"): "merging it changes nothing in main"}


# Reasons to keep

def finished_tree(world) -> Path:
    world.branch("done", "a")
    world.land("done")
    return world.tree("done")


def test_a_finished_worktree_goes_with_its_branch(world, look):
    path = finished_tree(world)
    (path / "__pycache__").mkdir()
    (path / "__pycache__/a.pyc").write_text("")
    (path / "build").mkdir()
    for folder in ("__pycache__", "build"):
        os.utime(path / folder, (LONG_AGO, LONG_AGO))
    assert removable(look()) == {("worktree", "done"): "in main", ("local", "done"): "in main"}
    report = look("--apply")
    assert {i["result"] for i in report["removable"]} == {"removed"} and world.code == 0
    assert not path.exists() and "done" not in git(world.repo, "branch", "--list")


@pytest.mark.parametrize("reason, arrange", [
    ("in use", lambda w, p: w.used.append(f"python {p}/a")),
    ("something installed names it", lambda w, p: w.installed.append(f"ExecStart={p}/run")),
    ("locked", lambda w, p: git(w.repo, "worktree", "lock", str(p))),
    ("changed recently", lambda w, p: os.utime(p / "a")),
    ("unfinished rebase, merge or bisect", lambda w, p: (w.repo / ".git/worktrees/done/BISECT_LOG").write_text("")),
])
def test_a_finished_worktree_stays(world, look, reason, arrange):
    path = finished_tree(world)
    arrange(world, path)
    report = look("--apply")
    assert not report["removable"] and report["kept"] == {reason: 1, "checked out": 1}
    assert path.exists()


def test_a_longer_name_is_not_this_worktree(world, look):
    world.used.append(f"python {finished_tree(world)}-2/a")
    assert len(removable(look())) == 2


@pytest.mark.parametrize("name, note, hide", [
    ("new.txt", "1 uncommitted file(s): new.txt", False), ("a", "1 uncommitted file(s): a", False),
    ("a", "1 uncommitted file(s): a", True), (".env", "1 ignored file(s): .env", False),
])
def test_files_are_never_removed_but_reported(world, look, name, note, hide):
    path = finished_tree(world)
    if hide:
        git(path, "update-index", "--assume-unchanged", name)
    (path / name).write_text("mine\n")
    world.age(path)
    report = look("--apply")
    assert not report["removable"] and (path / name).read_text() == "mine\n"
    assert decisions(report)["done"]["notes"] == [f"finished, but holds {note}"]


def test_programs_that_cannot_be_seen_keep_every_worktree(world, look, monkeypatch, capsys):
    path = finished_tree(world)

    def blind():
        raise branches.Problem("sandbox")
    monkeypatch.setattr(branches, "in_use", blind)
    report = world.report("--apply", capsys=capsys)
    assert world.code == 1 and report["doc"]["problems"] and path.exists()
    assert not report["demo"]["removable"]


def test_only_real_build_output_goes(world, look, capsys):
    (world.repo / ".gitignore").write_text(".artifacts/*\nbuild/\ntest-results/\n")
    world.commit(world.repo, "rules")
    git(world.repo, "push", "-q", "origin", "main")
    path = finished_tree(world)

    def put(name: str) -> dict:
        shutil.rmtree(path / name.split("/")[0], ignore_errors=True)
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text("mine\n")
        for where, _, files in os.walk(path):
            for entry in ["", *files]:
                os.utime(os.path.join(where, entry), (LONG_AGO, LONG_AGO))
        report = look("--apply")
        shown = decisions(report)["done"]["notes"] if not report["removable"] else []
        if (path / name.split("/")[0]).exists():
            shutil.rmtree(path / name.split("/")[0])
        return shown
    for name, folder in ((".artifacts/build/receipt.json", ".artifacts/build/"), ("test-results/review.md", "test-results/"),
                         ("build/nested/.git/config", "build/")):
        assert put(name) == [f"finished, but holds 1 ignored file(s): {folder}"]
    (path / "build/deep").mkdir(parents=True)
    (path / "build/deep/new").write_text("")
    for folder in ("build", "build/deep"):
        os.utime(path / folder, (LONG_AGO, LONG_AGO))
    assert look("--apply")["kept"]["changed recently"] == 1  # by the time of a file inside
    os.utime(path / "build/deep/new", (LONG_AGO, LONG_AGO))
    assert look()["removable"][0]["drops"] == ["build/"]
    branches.main(["--root", str(world.dev)])
    assert f"without a copy:\n  {path}: build/" in capsys.readouterr().out


def test_a_hidden_folder_is_not_a_missing_one_when_programs_cannot_be_seen(world, look, monkeypatch):
    path = finished_tree(world)
    path.rename(world.base / "hidden")

    def blind():
        raise branches.Problem("sandbox")
    monkeypatch.setattr(branches, "in_use", blind)
    report = look("--apply")
    assert not report["removable"] and report["kept"] == {"programs could not be checked": 1, "checked out": 1}
    assert "done" in git(world.repo, "branch", "--list") and str(path) in git(world.repo, "worktree", "list")


def test_a_symbolic_ref_and_its_target_stay(world, look):
    world.branch("target", "a")
    world.land("target")
    git(world.repo, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
    git(world.repo, "symbolic-ref", "refs/heads/other", "refs/heads/target")
    git(world.server, "symbolic-ref", "refs/heads/there", "refs/heads/main")
    before = git(world.repo, "for-each-ref", "refs/heads"), git(world.server, "for-each-ref")
    report = look("--apply")
    assert not report["removable"] and report["kept"] == {"a symbolic ref names it": 1}
    assert before == (git(world.repo, "for-each-ref", "refs/heads"), git(world.server, "for-each-ref"))


def test_a_worktree_with_a_submodule_is_kept_not_failed(world, look):
    tip = git(world.repo, "rev-parse", "HEAD")
    git(world.repo, "checkout", "-q", "-b", "done")
    git(world.repo, "update-index", "--add", "--cacheinfo", f"160000,{tip},part")
    git(world.repo, "commit", "-qm", "submodule")
    git(world.repo, "checkout", "-q", "main")
    world.land("done")
    path = world.tree("done")
    report = look("--apply")
    assert world.code == 0 and report["kept"]["holds a submodule"] == 1 and path.exists()


def test_a_refused_push_is_a_failure_without_credentials(world, look, monkeypatch):
    world.branch("done", "a", push=True)
    world.land("done")
    git(world.repo, "branch", "-D", "done")
    real = branches.run

    def refuse(argv, *args, **more):
        if "push" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "error: failed to push to https://me:s3cret@example.org/r")
        return real(argv, *args, **more)
    monkeypatch.setattr(branches, "run", refuse)
    result = look("--apply")["removable"][0]["result"]
    assert world.code == 1 and result == "failed: error: failed to push to https://example.org/r"


def test_a_brand_new_repository_is_reported_without_a_failure(world, capsys):
    git(world.base, "init", "-q", "-b", "main", str(world.dev / "new"))
    report = world.report("--apply", capsys=capsys)
    assert world.code == 0 and not report["new"]["problems"]
    assert report["new"]["decide"][0]["notes"] == ["no remote and no main branch, so nothing in it was judged"]


def test_a_registration_without_a_folder(world, look):
    world.branch("done", "a")
    world.branch("open", "b")
    world.land("done")
    loose = world.dev / "demo.worktrees/loose"
    git(world.repo, "worktree", "add", "-q", "--detach", str(loose), "main")
    world.commit(loose, "nowhere-else")
    for path in (world.tree("done"), world.tree("open"), loose):
        shutil.rmtree(path)
    report = look("--apply")
    assert {k for k in removable(report) if k[0] == "registration"} == {("registration", "done"), ("registration", "open")}
    assert "open" in git(world.repo, "branch", "--list")  # its commits are not in main
    assert [Path(w).name for w in decisions(report) if w.startswith("/")] == ["loose"]
    assert "loose" in git(world.repo, "worktree", "list")


def test_branches_that_stay(world, look):
    world.branch("fresh", "a", push=True, at=int(time.time()))
    world.land("fresh")
    base = world.branch("base", "b", push=True)
    world.land("base")
    world.pull(3, "open", "on-top", world.branch("on-top", "c", push=True), base="base")
    world.branch("release", push=True)
    git(world.repo, "branch", "kept/one")
    git(world.repo, "config", "agentops.keep", "kept/*")
    report = look("--apply")
    assert base and not report["removable"] and not report["decide"]
    assert report["kept"] == {"changed recently": 2, "an open pull request needs it": 2}


def test_server_branches_of_others_and_unread_pull_requests(world, look):
    world.branch("done", "a", push=True)
    world.land("done")
    world.branch("open", "b", push=True)
    world.forge.ours = False
    assert set(removable(look())) == {("local", "done")}
    world.tree("done")
    for unread in branches.Problem("no network"), branches.NotServed("repository-unregistered"):
        world.forge = unread  # an open pull request could need the branch, even if main has its commits
        report = look()
        assert (world.code, report["not_served"]) == ((0, True) if unread.args[0] != "no network" else (1, False))
        assert set(removable(report)) == {("worktree", "done")} and not report["decide"]
        assert report["kept"]["its pull requests could not be read"] == 1


# Moving targets

def test_what_moved_after_the_inventory_stays(world, look, monkeypatch):
    path = finished_tree(world)
    world.branch("here", "h")
    world.land("here")
    world.branch("there", "t", push=True)
    world.land("there")
    git(world.repo, "branch", "-D", "there")
    other = world.base / "other"
    git(world.base, "clone", "-q", str(world.server), str(other))
    real = branches.save

    def save_then_others_work(report, folder):
        real(report, folder)
        world.commit(path, "new-in-worktree")
        git(world.repo, "update-ref", "refs/heads/here", git(path, "rev-parse", "HEAD"))
        git(other, "checkout", "-q", "there")
        world.commit(other, "new-on-server")
        git(other, "push", "-q", "origin", "there")
    monkeypatch.setattr(branches, "save", save_then_others_work)
    report = look("--apply")
    assert {(i["kind"], i["result"]) for i in report["removable"]} == {
        ("worktree", "kept: moved"), ("local", "kept: checked out"), ("local", "kept: moved"), ("server", "kept: moved")}
    assert path.exists() and git(world.server, "rev-parse", "there") == git(other, "rev-parse", "HEAD")


# The safety copy

def test_everything_removed_comes_back_from_the_safety_copy(world, capsys):
    amended = world.branch("squashed", "a", push=True)
    git(world.repo, "checkout", "-q", "squashed")
    (world.repo / "a").write_text("second try\n")
    git(world.repo, "commit", "-qa", "--amend", "-m", "again")
    tip = git(world.repo, "rev-parse", "HEAD")
    git(world.repo, "push", "-qf", "origin", "squashed")
    git(world.repo, "checkout", "-q", "main")
    world.commit(world.repo, "a", "third\n")
    git(world.repo, "push", "-q", "origin", "main")
    world.pull(5, "merged", "squashed", tip)
    path = world.tree("squashed")
    report = world.report("--apply", capsys=capsys)
    assert world.code == 0 and {i["kind"] for i in report["demo"]["removable"]} == {"worktree", "local", "server"}
    assert not path.exists() and not git(world.server, "branch", "--list", "squashed")
    assert not git(world.repo, "for-each-ref", "refs/safety")

    # nothing but the safety copy knows the commits any more
    git(world.repo, "reflog", "expire", "--all", "--expire=now")
    git(world.repo, "gc", "-q", "--prune=now")
    git(world.server, "update-ref", "-d", "refs/pull/5/head")
    with pytest.raises(subprocess.CalledProcessError):
        git(world.repo, "cat-file", "-e", tip)
    subprocess.run(["sh", Path(report["doc"]["safety_copy"]) / "demo/restore.sh"], check=True)
    assert git(world.repo, "rev-parse", "squashed") == git(world.server, "rev-parse", "squashed") == tip
    assert git(path, "branch", "--show-current") == "squashed" and (path / "a").read_text() == "second try\n"
    assert git(world.repo, "cat-file", "-t", amended) == "commit"  # the first try, which only the reflog knew


def test_the_way_back_when_main_has_every_commit(world, capsys):
    path = finished_tree(world)
    loose = world.dev / "demo.worktrees/it's loose"
    git(world.repo, "worktree", "add", "-q", "--detach", str(loose), "done")
    world.age(loose)
    git(world.repo, "push", "-q", "origin", "done")
    report = world.report("--apply", capsys=capsys)
    assert len(report["demo"]["removable"]) == 4 and not path.exists() and not loose.exists()
    safe = Path(report["doc"]["safety_copy"]) / "demo"
    assert [p.name for p in safe.iterdir()] == ["restore.sh"]
    subprocess.run(["sh", safe / "restore.sh"], check=True)
    assert git(path, "branch", "--show-current") == "done" and git(loose, "branch", "--show-current") == ""
    assert git(world.repo, "rev-parse", "done") == git(world.server, "rev-parse", "done") == git(loose, "rev-parse", "HEAD")


def test_nothing_goes_without_a_safety_copy(world, look, monkeypatch):
    tip = world.branch("squashed", "a")
    world.pull(5, "merged", "squashed", tip)
    real = branches.git

    def no_bundle(where, *args, **more):
        if args[:2] == ("bundle", "verify"):
            raise branches.Problem("git bundle failed: disk full")
        return real(where, *args, **more)
    monkeypatch.setattr(branches, "git", no_bundle)
    report = look("--apply")
    assert world.code == 1 and "disk full" in report["problems"][0]
    assert git(world.repo, "rev-parse", "squashed") == tip and not git(world.repo, "for-each-ref", "refs/safety")


def test_old_copies_go_when_newer_ones_exist(tmp_path):
    for n in range(9):
        (tmp_path / f"2026010{n + 1}T000000Z").mkdir()
        os.utime(tmp_path / f"2026010{n + 1}T000000Z", (LONG_AGO - 86400, LONG_AGO - 86400))
    os.utime(tmp_path / "20260101T000000Z")  # young, whatever its rank
    branches.drop_old_copies(tmp_path, time.time())
    assert sorted(p.name[7] for p in tmp_path.iterdir()) == ["1", "4", "5", "6", "7", "8", "9"]


# What needs a decision, and what was not read

def test_open_work_is_listed_once_with_its_age(world, look):
    world.branch("old", "a", push=True)
    path = world.tree("old")
    world.branch("young", "b", at=int(time.time()) - 5 * 86400)
    world.pull(4, "open", "reviewed", world.branch("reviewed", "c"))
    world.pull(6, "closed", "old", git(world.repo, "rev-parse", "old"))
    report = look()
    assert not removable(report)
    entry = decisions(report).pop("old")
    assert set(decisions(report)) == {"old"} and entry["where"] == [str(path), "local", "server"]
    assert entry["notes"] == ["1 commit(s) not in main", "pull request #6 was closed without merging"]


def test_work_touched_in_one_place_is_not_stale_in_another(world, look):
    world.branch("work", "a", push=True)
    git(world.repo, "checkout", "-q", "work")
    world.commit(world.repo, "b", at=int(time.time()))
    git(world.repo, "checkout", "-q", "main")
    assert not decisions(look())


def test_stashes_and_the_main_checkout(world, look):
    (world.repo / "base").write_text("set aside\n")
    git(world.repo, "stash", "push", "-qm", "for later")
    assert [e["notes"] for w, e in decisions(look()).items() if w.startswith("stash ")] == [["On main: for later"]]
    git(world.repo, "checkout", "-q", "-b", "elsewhere")
    (world.repo / "new.txt").write_text("")
    (world.repo / ".auditctl").mkdir()
    (world.repo / ".auditctl/auditctl.db-wal").write_text("")
    assert decisions(look())["main checkout"]["notes"] == ["it is on elsewhere", "1 uncommitted file(s): new.txt"]


def test_unpushed_commits_on_main(world, look):
    world.commit(world.repo, "never-pushed")
    assert decisions(look())["main"]["notes"] == ["1 commit(s) not in main"]


def test_one_broken_repository_does_not_stop_the_others(world, capsys):
    world.branch("done", "a")
    world.land("done")
    broken = world.clone("broken")
    shutil.rmtree(world.base / "broken.git")
    report = world.report("--apply", capsys=capsys)
    assert world.code == 1 and "ls-remote failed" in report["broken"]["problems"][0] and broken.exists()
    assert report["demo"]["removable"][0]["result"] == "removed"
    assert branches.main(["--last"]) == 1
    text = capsys.readouterr().out
    assert "1 NOT READ IN FULL" in text and "COULD NOT BE READ OR DONE\n  broken" in text


def test_a_forge_that_keeps_merged_branches_is_named(world, capsys):
    world.forge.deletes_merged = False
    branches.main(["--root", str(world.dev)])
    assert "THE FORGE KEEPS MERGED BRANCHES (switch on deletion after merging)\n  demo" in capsys.readouterr().out


def test_the_report_changes_nothing_and_a_part_is_not_the_last_report(world, look):
    path = finished_tree(world)
    before = git(world.repo, "for-each-ref", "refs/heads"), git(world.repo, "worktree", "list")
    look("--repo", "demo")
    assert branches.last_report() is None
    look()
    assert branches.last_report() and path.exists()
    assert before == (git(world.repo, "for-each-ref", "refs/heads"), git(world.repo, "worktree", "list"))
    assert not list((world.base / "state/agentops/branches/safety").iterdir())


def test_wrong_use(world):
    for words in (["timer"], ["timer", "start"], ["install"], ["--apply", "--last"], ["--root", str(world.dev), "--repo", "x"]):
        with pytest.raises(SystemExit) as stop:
            branches.main(words)
        assert stop.value.code == 2


# What is read from the machine and the forges

def test_running_programs_and_installed_files(tmp_path, monkeypatch):
    place = tmp_path / "dev/demo.worktrees/x"
    place.mkdir(parents=True)
    (tmp_path / "dev/demo/.git").mkdir(parents=True)
    monkeypatch.setattr(branches, "HOST_PID_NAMESPACE", os.readlink("/proc/self/ns/pid"))
    monkeypatch.setattr(branches.shutil, "which", lambda name: None)
    with subprocess.Popen(["sleep", "60"], cwd=place) as sleeper:
        try:
            assert branches.named(str(place), branches.in_use())
        finally:
            sleeper.kill()
    assert not branches.named(str(place), branches.in_use())
    monkeypatch.setattr(branches, "HOST_PID_NAMESPACE", "pid:[1]")
    with pytest.raises(branches.Problem):
        branches.in_use()

    monkeypatch.setenv("HOME", str(tmp_path))
    assert not branches.named(str(place), branches.installed(tmp_path / "dev"))
    (tmp_path / ".local/bin").mkdir(parents=True)
    (tmp_path / ".local/bin/tool").symlink_to("../../dev/demo.worktrees/x/bin/tool")
    assert branches.named(str(place), branches.installed(tmp_path / "dev"))


def test_the_forges_answers(tmp_path, monkeypatch):
    """credctl and curl are stand-ins on PATH; what runs between them is the real thing."""
    tools = {"credctl": f"""#!{sys.executable}
import json, os, sys
open({str(tmp_path / 'credctl')!r}, "a").write(json.dumps(sys.argv[1:7]) + "\\n")
if "o/unknown" in sys.argv[4]: sys.exit("error: denied: the broker has no registered repository matching this "
    "request (repository-unregistered)\\n  fix: check the spelling, or ask the broker operator to register it")
if "o/excluded" in sys.argv[4]: sys.exit("broker request failed: forgejo-authorized-integration-unconfigured")
os.environ["FJ_TOKEN"] = "s3cret"; os.execvp(sys.argv[6], sys.argv[6:])
""", "curl": f"""#!{sys.executable}
import json, sys
assert sys.stdin.read() == 'header = "Authorization: token s3cret"\\n' and "s3cret" not in " ".join(sys.argv)
row = lambda n: dict(number=n, state="closed", merged=True, title="a\\u0085b\\u2028c", head=dict(ref="b"), base=dict(ref="main"))
url = sys.argv[-1]
if "o/broken" in url and url.endswith("page=2"): sys.exit("curl: (22) The requested URL returned error: 502")
pages = dict([("1", [row(1)]), ("2", [row(2)])])
print(json.dumps(pages.get(url.rpartition("page=")[2], []) if "pulls?" in url else dict(
    permissions=dict(admin=True), archived=False, default_delete_branch_after_merge=False), ensure_ascii=False))
"""}
    (tmp_path / "bin").mkdir()
    for name in ("credctl", "curl"):
        (tmp_path / "bin" / name).write_text(tools[name])
        (tmp_path / "bin" / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setenv("AGENTOPS_FORGEJO_URL", "https://git.example.org")
    real = branches.run

    def run(argv, stdin="", timeout=0):
        if argv[0] == "gh":
            out = {"viewerPermission": "ADMIN", "isArchived": False, "deleteBranchOnMerge": False} if argv[1] == "repo" \
                else [{"number": 1, "state": "MERGED", "headRefName": "b", "baseRefName": "main"}]
        else:
            return real(argv, stdin, timeout)
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")
    monkeypatch.setattr(branches, "run", run)
    pull = dict(number=1, state="merged", branch="b", base="main")
    assert branches.ask_forge("https://github.com/o/r.git") == branches.Forge(True, False, [pull])
    assert branches.ask_forge("https://git.example.org/o/r.git") == branches.Forge(True, False, [pull, {**pull, "number": 2}])
    assert [json.loads(line) for line in (tmp_path / "credctl").read_text().splitlines()] == [
        ["exec", "repo.read", "--repository", "forgejo:o/r", "--", "bash"]]  # one credential for all pages
    for bad, said, kind in (("unknown", "repository-unregistered", branches.NotServed), ("broken", "502", branches.Problem),
                            ("excluded", "integration-unconfigured", branches.NotServed)):
        with pytest.raises(branches.Problem, match=said) as caught:
            branches.ask_forge(f"https://git.example.org/o/{bad}.git")
        assert type(caught.value) is kind
    assert branches.ask_forge("https://elsewhere.example/o/r") is None


def test_a_repository_the_broker_does_not_serve_is_told_and_no_failure(world, capsys):
    world.forge = branches.NotServed("the Forgejo request failed: repository-unregistered")
    demo = world.report(capsys=capsys)["demo"]
    assert (world.code, demo["problems"], demo["not_served"]) == (0, [], True)
    assert branches.main(["--root", str(world.dev), "--last"]) == 0
    assert "THE BROKER DOES NOT SERVE THESE" in capsys.readouterr().out
    world.forge = branches.Problem("the Forgejo request failed: 502")
    assert world.report(capsys=capsys)["demo"]["problems"] and world.code == 1
