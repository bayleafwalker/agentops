"""`agentops user-skills`: links that can be repeated and taken back, and never touch anything else."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import user_skills  # noqa: E402

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def world(tmp_path):
    root, home = tmp_path / "checkout", tmp_path / "home"
    (root / ".git").mkdir(parents=True)
    for name in user_skills.SKILLS:
        (root / "user-skills" / name).mkdir(parents=True)
        (root / "user-skills" / name / "SKILL.md").write_text("first")
    home.mkdir()
    return root, home, lambda *argv: user_skills.main([*argv, "--home", str(home)], root=root)


def tree(home):
    return sorted(str(p.relative_to(home)) for p in home.rglob("*") if p.is_symlink() or not p.is_dir())


def test_install_repeat_update_and_way_back(world):
    root, home, run = world
    assert run("install", "--dry-run") == 0 and list(home.iterdir()) == []
    assert run("status") == 1
    assert run("install") == 0 and run("install") == 0 and run("status") == 0
    files = [home / place / "before-asking-the-user" / "SKILL.md" for place in user_skills.PLACES.values()]
    (root / "user-skills/before-asking-the-user/SKILL.md").write_text("second")
    assert [f.read_text() for f in files] == ["second"] * 3
    assert run("remove", "--dry-run") == 0 and run("status") == 0
    assert run("remove") == 0 and run("remove") == 0 and tree(home) == []
    assert (root / "user-skills/before-asking-the-user/SKILL.md").read_text() == "second"


@pytest.mark.parametrize("kind", ["folder", "link", "broken link"])
def test_what_someone_else_put_there_stays(world, kind, capsys):
    _, home, run = world
    place = home / ".agents/skills/before-asking-the-user"
    place.parent.mkdir(parents=True)
    if kind == "folder":
        place.mkdir()
        (place / "SKILL.md").write_text("mine")
    else:
        place.symlink_to(home if kind == "link" else home / "gone")
    before = tree(home)
    assert run("install") == 2 and "Nothing was changed" in capsys.readouterr().err
    assert run("remove") == 0
    assert tree(home) == before


def test_a_temporary_worktree_is_refused(world):
    root, home, run = world
    (root / ".git").rmdir()
    (root / ".git").write_text("gitdir: elsewhere")
    assert run("install") == 2 and list(home.iterdir()) == []


def test_the_skill_is_short_and_what_it_names_exists():
    text = (REPO / "user-skills/before-asking-the-user/SKILL.md").read_text()
    head = re.match(r"---\nname: before-asking-the-user\ndescription: (.+)\n---\n", text)
    assert head and len(head[1]) < 500 and len(text) < 4500
    import todo
    commands = set(re.findall(r"agentops todo ([a-z][a-z-]+)", text))
    assert commands <= set(todo._parser()._subparsers._group_actions[0].choices)
    guide = (REPO / "docs/runbooks/todo.md").read_text()
    assert "\n## For agents\n" in guide and "\n## Reviewed" in guide  # the skill prints what lies between
