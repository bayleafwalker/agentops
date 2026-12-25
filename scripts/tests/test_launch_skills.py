"""The skills a worker would load are compared with their reviewed version before every launch."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPTS = Path(__file__).parents[1]
sys.path.insert(0, str(SCRIPTS))
import launch_skills  # noqa: E402

SKILL = "---\nname: {0}\ndescription: d\n---\nRun tools/{0}.sh first.\n"


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def commit(tree):
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "work", "--allow-empty")


@pytest.fixture
def tree(tmp_path):
    """A clone on its own branch, with two skills behind links as in this repository."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    for name in ("one", "two"):
        write(origin / "skills" / name / "SKILL.md", SKILL.format(name))
        write(origin / "tools" / f"{name}.sh", "true\n")
        (origin / ".claude" / "skills").mkdir(parents=True, exist_ok=True)
        (origin / ".claude" / "skills" / name).symlink_to(f"../../skills/{name}")
    commit(origin)
    git(tmp_path, "clone", "-q", str(origin), "tree")
    git(tmp_path / "tree", "checkout", "-qb", "work")
    return tmp_path / "tree"


def refusal(tree, **kwargs):
    with pytest.raises(launch_skills.SkillsChanged) as caught:
        launch_skills.check(tree, **kwargs)
    return str(caught.value)


def test_unchanged_skills_start(tree):
    result = launch_skills.check(tree)
    assert result["compared"] == 2 and result["accepted"] == {} and result["unverified"] == []


def test_a_new_commit_elsewhere_starts_and_is_recorded_as_unverified(tree):
    write(tree / "README.md", "work\n")
    commit(tree)
    write(tree / "notes.txt", "uncommitted\n")
    assert launch_skills.check(tree)["unverified"] == [".claude/skills/one", ".claude/skills/two"]


def change_text(tree):
    write(tree / "skills/one/SKILL.md", SKILL.format("one") + "More.\n")


def change_permissions(tree):
    write(tree / "skills/one/SKILL.md", SKILL.format("one").replace("d\n---", "d\nallowed-tools: Bash\n---"))


def change_reference(tree):
    write(tree / "tools/one.sh", "false\n")


def add_file(tree):
    write(tree / "skills/one/extra.py", "x\n")


def drop_link(tree):
    (tree / ".claude/skills/one").unlink()


def drop_source(tree):
    for path in (tree / "skills/one").iterdir():
        path.unlink()
    (tree / "skills/one").rmdir()


def retarget(tree):
    drop_link(tree)
    (tree / ".claude/skills/one").symlink_to("../../skills/two")


def replace_by_copy(tree):
    drop_link(tree)
    write(tree / ".claude/skills/one/SKILL.md", SKILL.format("one"))


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("change", [change_text, change_permissions, change_reference, add_file, drop_link,
                                    drop_source, retarget, replace_by_copy])
def test_a_changed_or_dropped_skill_stops_until_it_is_accepted(tree, change, committed):
    change(tree)
    if committed:
        commit(tree)
    message = refusal(tree)
    assert ".claude/skills/one: " in message and "nothing was started" in message
    flags = [message.split("--accept-skill ")[i].split()[0] for i in range(1, message.count("--accept-skill ") + 1)]
    result = launch_skills.check(tree, accept=flags)
    assert ".claude/skills/one" in result["accepted"]


@pytest.mark.parametrize("root", launch_skills.ROOTS)
def test_an_added_skill_stops_in_every_load_directory(tree, root):
    write(tree / root / "new" / "SKILL.md", SKILL.format("new"))
    assert f"{root}/new: added" in refusal(tree)


def test_nested_skills_and_directories_above_the_working_directory_count(tree):
    write(tree / "sub/.agents/skills/group/deep/SKILL.md", SKILL.format("deep"))
    assert "sub/.agents/skills/group/deep: added" in refusal(tree / "sub")
    change_text(tree)
    assert ".claude/skills/one: " in refusal(tree / "sub")


def test_the_last_skill_can_not_vanish_unseen(tree):
    git(tree, "rm", "-rq", ".claude", "skills")
    commit(tree)
    message = refusal(tree)
    assert "one: dropped" in message and "two: dropped" in message


def test_accepting_one_skill_does_not_accept_another(tree):
    change_text(tree)
    drop = tree / ".claude/skills/two"
    drop.unlink()
    message = refusal(tree, accept=["one"])
    assert "two: dropped" in message and "skills/one: " not in message
    assert "names no changed skill: typo" in refusal(tree, accept=["one", "two", "typo"])


def test_a_skill_the_prompt_names_by_path_is_compared(tree):
    write(tree / "skills/three/SKILL.md", SKILL.format("three"))
    assert launch_skills.check(tree)["compared"] == 2
    assert "skills/three: added" in refusal(tree, named=["skills/three"])


def test_newer_skills_on_the_default_branch_are_not_a_change_here(tree):
    origin = tree.parent / "origin"
    change_text(origin)
    commit(origin)
    git(tree, "fetch", "-q")
    assert launch_skills.check(tree)["accepted"] == {}


def test_skills_without_a_reviewed_version_stop(tree):
    git(tree, "remote", "remove", "origin")
    assert "--skills-base" in refusal(tree)
    assert launch_skills.check(tree, base="HEAD")["compared"] == 2
    assert "not a commit" in refusal(tree, base="nowhere")


def test_file_modes_count_unless_git_ignores_them(tree):
    (tree / "skills/one/SKILL.md").chmod(0o755)
    assert "file-mode-changed" in refusal(tree)
    git(tree, "config", "core.fileMode", "false")
    assert launch_skills.check(tree)["accepted"] == {}


def test_an_ignored_local_file_is_recorded_and_does_not_stop(tree):
    write(tree.parent / "origin/skills/one/SKILL.md", SKILL.format("one") + "Use .envrc here.\n")
    write(tree.parent / "origin/.gitignore", ".envrc\n")
    commit(tree.parent / "origin")
    git(tree, "pull", "-q", "origin", "main")
    launch_skills.check(tree)
    write(tree / ".envrc", "x\n")
    assert ".claude/skills/one" in launch_skills.check(tree)["unverified"]


def test_the_check_leaves_the_repository_alone(tree):
    before = git(tree, "status", "--porcelain"), git(tree, "worktree", "list"), git(tree, "for-each-ref")
    launch_skills.check(tree)
    assert before == (git(tree, "status", "--porcelain"), git(tree, "worktree", "list"), git(tree, "for-each-ref"))


# ---- the real launch paths


@pytest.fixture
def worker(tmp_path, monkeypatch):
    """A stand-in for codex that leaves a mark when it is started."""
    program = tmp_path / "bin" / "codex"
    write(program, "#!/bin/sh\n[ \"$2\" = --help ] && echo '--model -s --output-last-message' && exit 0\n"
                   f"touch '{tmp_path}/started'\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}:{os.environ['PATH']}")
    return tmp_path / "started"


def dispatch(tree, *extra):
    status = tree.parent / "status.json"
    result = subprocess.run([sys.executable, str(SCRIPTS / "dispatch_run.py"), "--worker", "codex", "--model", "m",
                             "--worktree", str(tree), "--status-file", str(status), *extra, "work"],
                            capture_output=True, text=True)
    return result, json.loads(status.read_text()) if status.exists() else None


def test_dispatch_starts_with_reviewed_skills_and_records_the_check(tree, worker):
    result, record = dispatch(tree)
    assert result.returncode == 0 and worker.exists()
    assert record["skills"]["compared"] == 2 and record["skills"]["seconds"] > 0


@pytest.mark.parametrize("change", [change_text, drop_link])
def test_dispatch_does_not_start_with_a_changed_or_dropped_skill(tree, worker, change):
    change(tree)
    for extra in ((), ("--dry-run",)):
        result, record = dispatch(tree, *extra)
        assert result.returncode == 2 and record is None and not worker.exists()
        assert ".claude/skills/one: " in result.stderr and "--accept-skill one" in result.stderr
    result, record = dispatch(tree, "--accept-skill", "one")
    assert result.returncode == 0 and worker.exists()
    assert list(record["skills"]["accepted"]) == [".claude/skills/one"]


def test_a_codex_successor_does_not_start_with_a_changed_skill(tree, monkeypatch, capsys):
    import handoff_codex
    monkeypatch.setattr(handoff_codex.handoff_mod, "read_handoff", lambda path: {"state": {"repos": []}})
    monkeypatch.setattr(handoff_codex.handoff_mod, "validate_handoff", lambda *a, **k: [])
    monkeypatch.setattr(handoff_codex, "writable_roots_for", lambda *a: [])
    connected = []

    def connect(*args, **kwargs):
        connected.append(1)
        raise ConnectionError
    monkeypatch.setattr(handoff_codex, "_connect", connect)
    arguments = ["launch", str(tree / "h.json"), "--cwd", str(tree)]
    with pytest.raises(ConnectionError):  # reviewed skills: it goes on to start the thread
        handoff_codex.main(arguments)
    change_text(tree)
    assert handoff_codex.main(arguments) == 1 and connected == [1]
    assert ".claude/skills/one: " in capsys.readouterr().err


def test_the_scheduled_session_does_not_start_with_a_changed_skill(tree, monkeypatch):
    import session_mechanization_trigger as trigger
    started = []
    real = subprocess.run

    def run(command, *args, **kwargs):
        if command[0] == "claude":
            started.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        return real(command, *args, **kwargs)
    monkeypatch.setattr(trigger, "REPO_ROOT", tree)
    monkeypatch.setattr(subprocess, "run", run)
    session = {"skill": "skills/one/SKILL.md", "instruction": "", "add_dirs": []}
    assert trigger._run_skill_session(**session).returncode == 0 and len(started) == 1
    drop_link(tree)  # the prompt points at the skill itself, not at the link
    change_text(tree)
    result = trigger._run_skill_session(**session)
    assert result.returncode == 2 and "skills/one: " in result.stderr and len(started) == 1
