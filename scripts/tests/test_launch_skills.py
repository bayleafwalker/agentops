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
    assert result["compared"] == 2 and result["accepted"] == {} and result["unverified"] == {}


def test_a_new_commit_elsewhere_starts_and_is_recorded_as_unverified(tree):
    write(tree / "README.md", "work\n")
    commit(tree)
    write(tree / "notes.txt", "uncommitted\n")
    assert list(launch_skills.check(tree)["unverified"]) == [".claude/skills/one", ".claude/skills/two"]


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
    assert "dependency-added: .envrc" in launch_skills.check(tree)["unverified"][".claude/skills/one"]


def test_the_local_exclude_file_of_the_repository_counts(tree):
    review(tree, {"skills/one/SKILL.md": SKILL.format("one") + "Use .envrc here.\n"})
    write(tree / ".envrc", "x\n")
    assert "dependency-added: .envrc" in refusal(tree)
    write(tree / ".git/info/exclude", ".envrc\n")
    assert launch_skills.check(tree)["accepted"] == {}


def review(tree, files):
    """Put files on the default branch and bring them here."""
    for name, text in files.items():
        write(tree.parent / "origin" / name, text)
    commit(tree.parent / "origin")
    git(tree, "pull", "-q", "origin", "main")
    return launch_skills.check(tree)


def test_an_ignore_rule_of_this_branch_does_not_hide_a_file(tree):
    review(tree, {"skills/one/SKILL.md": SKILL.format("one") + "Use local.sh here.\n"})
    write(tree / "local.sh", "x\n")
    write(tree / ".gitignore", "local.sh\n")
    assert "dependency-added: local.sh" in refusal(tree)


# OpenCode loads single files too, and Claude Code and OpenCode load commands.
@pytest.mark.parametrize("name", [".agents/skills/flat.md", ".claude/skills/flat.md", ".opencode/skills/flat.md",
                                  ".claude/commands/group/flat.md", ".opencode/commands/flat.md"])
def test_single_files_that_load_are_compared(tree, name):
    write(tree / name, "Do it.\n")
    assert f"{name}: added" in refusal(tree)
    (tree / name).unlink()
    assert name in review(tree, {name: "Do it.\n"})["unverified"]
    write(tree / name, "Do something else.\n")
    assert f"{name}: file-changed" in refusal(tree)
    (tree / name).unlink()
    assert f"{name}: dropped" in refusal(tree)


@pytest.mark.parametrize("config", launch_skills.CONFIGS)
def test_skill_directories_that_opencode_is_told_about_are_compared(tree, config):
    text = json.dumps({"skills": {"paths": ["more"]}})
    write(tree / config, text)
    assert f"{config}:skills: " in refusal(tree)
    (tree / config).unlink()
    assert review(tree, {config: text, "more/three/SKILL.md": SKILL.format("three")})["compared"] == 4
    write(tree / "more/three/SKILL.md", "other\n")
    assert "more/three: " in refusal(tree)
    git(tree, "checkout", "-q", "more")
    write(tree / config, json.dumps({"skills": {"paths": ["more"], "urls": ["https://example.com"]}}))
    assert f"{config}:skills: " in refusal(tree)
    write(tree / config, "// note\n" + text)  # the same entry
    assert launch_skills.check(tree)["accepted"] == {}


@pytest.mark.parametrize("text", ['{ // note\n "skills": ["./more"], }', '{ /* "a */ "\\u0073kills": ["./more"] }',
                                  '{"skills": ["TREE/more"]}'])
def test_opencode_configuration_is_read_as_opencode_reads_it(tree, text):
    text = text.replace("TREE", str(tree))
    review(tree, {"opencode.jsonc": text, "more/three/SKILL.md": SKILL.format("three")})
    write(tree / "more/three/SKILL.md", "other\n")
    write(tree / "more/four/SKILL.md", SKILL.format("four"))
    message = refusal(tree)
    assert "more/three: " in message and "more/four: added" in message


def test_opencode_configuration_that_can_not_be_read_stops(tree):
    with pytest.raises(launch_skills.SkillsChanged, match="opencode.jsonc:skills: cannot be read as JSON"):
        review(tree, {"opencode.jsonc": "{ what"})
    assert launch_skills.check(tree, accept=["opencode.jsonc:skills"])["accepted"]


def test_a_command_behind_a_linked_directory_is_compared(tree):
    (tree.parent / "origin/.opencode/commands").mkdir(parents=True)
    (tree.parent / "origin/.opencode/commands/group").symlink_to("../../cmds")
    review(tree, {"cmds/linked.md": "Do it.\n"})
    write(tree / "cmds/linked.md", "Do something else.\n")
    assert ".opencode/commands/group/linked.md: file-changed" in refusal(tree)


@pytest.mark.parametrize("name", ["tools/a.sh", "tools/d/b.sh", "far/c.sh"])
@pytest.mark.parametrize("reference", ["tools/*", "way/*", "tools/"])
def test_a_reference_covers_directories_and_links_inside_it(tree, reference, name):
    origin = tree.parent / "origin"
    (origin / "way").symlink_to("tools")
    (origin / "tools/far").symlink_to("../far")
    review(tree, {"tools/a.sh": "true\n", "tools/d/b.sh": "true\n", "far/c.sh": "true\n",
                  "skills/one/SKILL.md": SKILL.format("one") + f"Run `{reference}` in order.\n"})
    write(tree / name, "false\n")
    assert f"referenced-files-changed: {reference} ({name})" in refusal(tree)


def test_a_pattern_inside_the_skill_directory(tree):
    review(tree, {"docs/x/deep.md": "a\n", "skills/one/SKILL.md": SKILL.format("one") + "Read `../../docs/*` first.\n"})
    write(tree / "docs/x/deep.md", "b\n")
    assert "skills/one: " in refusal(tree)


def test_a_directory_made_after_the_review_is_recorded(tree):
    review(tree, {"skills/one/SKILL.md": SKILL.format("one") + "Write to `out/new/`.\n"})
    write(tree / "out/new/result.md", "x\n")
    assert any("out/new/" in reason for reason in launch_skills.check(tree)["unverified"][".claude/skills/one"])


def edit_script(tree):
    write(tree / "tools/d/a.sh", "false\n")


def add_script(tree):
    write(tree / "tools/d/b.sh", "false\n")


def drop_script(tree):
    (tree / "tools/d/a.sh").unlink()


def move_link(tree):
    (tree / "link").unlink()
    (tree / "link").symlink_to("skills")


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("reference", ["tools/d/", "link/d/"])
@pytest.mark.parametrize("change", [edit_script, drop_script, move_link])
def test_files_in_a_referenced_directory_or_behind_a_link_count(tree, change, reference, committed):
    if change is move_link and reference == "tools/d/":
        pytest.skip("no link on the way")
    (tree.parent / "origin/link").symlink_to("tools")
    review(tree, {"tools/d/a.sh": "true\n", "skills/one/SKILL.md": SKILL.format("one") + f"Run `{reference}` scripts.\n"})
    change(tree)
    if committed:
        commit(tree)
    assert "skills/one: " in refusal(tree)


@pytest.mark.parametrize("ignored", [False, True])
@pytest.mark.parametrize("committed", [False, True])
def test_new_files_in_a_referenced_directory_are_recorded_by_name(tree, ignored, committed):
    review(tree, {"tools/d/a.sh": "true\n",
                  "skills/one/SKILL.md": SKILL.format("one") + "Run `tools/d/` scripts.\n"})
    assert launch_skills.check(tree)["unverified"] == {}
    add_script(tree)
    if committed:
        commit(tree)
    if ignored:
        write(tree / ".gitignore", "b.sh\n")
    recorded = launch_skills.check(tree)["unverified"][".claude/skills/one"]
    assert "referenced-files-new: tools/d/ (tools/d/b.sh)" in recorded


def test_one_more_link_to_a_reviewed_skill_starts(tree):
    (tree / ".agents/skills").mkdir(parents=True)
    (tree / ".agents/skills/one").symlink_to("../../skills/one")
    assert ".agents/skills/one" in launch_skills.check(tree)["unverified"]
    change_text(tree)
    assert ".agents/skills/one: added" in refusal(tree)
    git(tree, "checkout", "-q", "skills")
    (tree / ".agents/skills/one").rename(tree / ".agents/skills/two")
    assert ".agents/skills/two: added" in refusal(tree)


def test_an_inherited_git_directory_is_not_touched(tree, monkeypatch):
    other = tree.parent / "origin"
    before = git(other, "symbolic-ref", "HEAD"), git(other, "status", "--porcelain")
    change_text(tree)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    message = refusal(tree)
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    assert ".claude/skills/one: " in message
    assert before == (git(other, "symbolic-ref", "HEAD"), git(other, "status", "--porcelain"))


def test_every_repository_variable_of_git_is_dropped():
    import skill_boundary
    assert set(git(SCRIPTS, "rev-parse", "--local-env-vars").split()) <= skill_boundary.GIT_REPOSITORY_ENV


def test_what_stops_the_comparison_stops_the_launch(tree, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("PATH", str(tree))
        assert "nothing was started" in refusal(tree)
    with monkeypatch.context() as patch:
        patch.setattr(launch_skills.tempfile, "tempdir", str(tree / "absent"))
        assert "nothing was started" in refusal(tree)
    closed = tree / ".claude/skills/closed"
    closed.mkdir(mode=0)
    try:
        if os.geteuid():
            assert "nothing was started" in refusal(tree)
    finally:
        closed.chmod(0o755)
    assert "not a directory" in refusal(tree / "absent")

    def slow(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
    monkeypatch.setattr(launch_skills.subprocess, "run", slow)
    assert "nothing was started" in refusal(tree)


def test_a_directory_outside_git_starts_without_skills_or_with_accepted_ones(tmp_path):
    assert launch_skills.check(tmp_path)["compared"] == 0
    write(tmp_path / ".agents/skills/one/SKILL.md", SKILL.format("one"))
    assert "not a git worktree" in refusal(tmp_path)
    assert launch_skills.check(tmp_path, accept=["one"])["reviewed"] is None


def test_the_record_names_a_base_that_the_caller_chose(tree):
    change_text(tree)
    commit(tree)
    assert launch_skills.check(tree, base="HEAD")["base"] == "HEAD"
    assert launch_skills.check(tree, accept=["one"])["base"] is None


def test_the_check_leaves_the_repository_alone(tree):
    before = git(tree, "status", "--porcelain"), git(tree, "worktree", "list"), git(tree, "for-each-ref")
    launch_skills.check(tree)
    assert before == (git(tree, "status", "--porcelain"), git(tree, "worktree", "list"), git(tree, "for-each-ref"))


# ---- the real launch paths


def package(tree, name="one", manifest=".claude-plugin"):
    """Move a skill into a plugin package, in place of its link, and merge that as reviewed."""
    root = tree / "packages" / name
    write(root / manifest / "plugin.json", json.dumps({"name": name}))
    (root / "skills").mkdir()
    (tree / "skills" / name).rename(root / "skills" / name)
    (tree / ".claude" / "skills" / name).unlink()
    return root


def reviewed(tree):
    commit(tree)
    git(tree, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(tree, "update-ref", "refs/remotes/origin/HEAD", "HEAD")


def test_replacing_a_load_link_with_a_package_is_not_silent(tree):
    package(tree)
    message = refusal(tree)
    assert ".claude/skills/one: dropped" in message and "packages/one/skills/one: added" in message


@pytest.mark.parametrize("path, text", [
    ("skills/one/SKILL.md", SKILL.format("one") + "more\n"),
    ("hooks/hooks.json", "{}\n"),
    (".claude-plugin/plugin.json", json.dumps({"name": "one", "hooks": "h.json"})),
])
@pytest.mark.parametrize("committed", [False, True])
def test_a_changed_package_in_place_of_the_link_stops(tree, path, text, committed):
    root = package(tree)
    reviewed(tree)
    assert launch_skills.check(tree)["compared"] == 2
    write(root / path, text)
    if committed:
        commit(tree)
    assert "packages/one/skills/one" in refusal(tree)


@pytest.mark.parametrize("manifest", [".claude-plugin", ".codex-plugin"])
def test_a_package_with_either_manifest_is_compared(tree, manifest):
    root = package(tree, manifest=manifest)
    reviewed(tree)
    write(root / "skills" / "one" / "SKILL.md", SKILL.format("one") + "more\n")
    assert "packages/one/skills/one" in refusal(tree)


def test_a_git_directory_that_is_no_repository_starts_with_accepted_skills(tmp_path):
    (tmp_path / ".git" / "info").mkdir(parents=True)
    write(tmp_path / ".claude" / "skills" / "one" / "SKILL.md", SKILL.format("one"))
    assert "no reviewed version" in refusal(tmp_path)
    assert list(launch_skills.check(tmp_path, accept=["one"])["accepted"]) == [".claude/skills/one"]


def test_a_repository_whose_packages_can_not_be_listed_stops(tree, monkeypatch):
    real = launch_skills._git
    monkeypatch.setattr(launch_skills, "_git",
                        lambda cwd, *args, **kw: None if args[0] == "ls-files" else real(cwd, *args, **kw))
    assert "cannot list the plugin packages" in refusal(tree, accept=["one"])


@pytest.mark.parametrize("manifest", [".claude-plugin", ".codex-plugin"])
def test_packaged_skills_alone_can_not_vanish_unseen(tree, manifest):
    package(tree, "one", manifest)
    package(tree, "two", manifest)
    reviewed(tree)
    git(tree, "rm", "-rq", "packages")
    assert "2 of 2 skills" in refusal(tree)


def test_a_package_at_the_repository_root_adds_no_skill_locations(tree):
    write(tree / ".claude-plugin" / "plugin.json", json.dumps({"name": "root"}))
    assert launch_skills._package_skills(tree) == []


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


def test_a_dispatched_worker_uses_git_in_its_own_worktree(tree, worker, monkeypatch):
    seen = tree.parent / "seen"
    program = Path(os.environ["PATH"].split(":")[0]) / "codex"
    program.write_text(program.read_text() + f"git rev-parse --show-toplevel > '{seen}'; git config a.b >> '{seen}'\n")
    for name, value in {"GIT_DIR": tree.parent / "origin/.git", "GIT_WORK_TREE": tree.parent / "origin",
                        "GIT_CONFIG_COUNT": 1, "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "kept"}.items():
        monkeypatch.setenv(name, str(value))
    result, record = dispatch(tree)
    assert result.returncode == 0 and record["branch"] == "work"
    assert seen.read_text().split() == [str(tree), "kept"]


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
    assert "skills: 2 compared with" in capsys.readouterr().err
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
