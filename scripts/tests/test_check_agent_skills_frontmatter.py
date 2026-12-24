"""Oracle for ``scripts/check_agent_skills_frontmatter.py``.

The repository's own agent files are checked here as well, so the lint runs in CI with
the rest of ``scripts/tests``.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import check_agent_skills_frontmatter as lint  # noqa: E402


def test_this_repository_declares_no_preloaded_skills():
    directory = ROOT / ".claude" / "agents"
    assert list(directory.glob("*.md")), "the lint would pass on nothing"
    assert lint.main([str(directory)]) == 0


@pytest.mark.parametrize("key", ["skills: [a]", "skills:", '"skills": a', "{name: x, skills: [a]}",
                                 "? skills", r'"\x73kills": a', "!!str skills: a", "&k skills: a",
                                 "*alias : a", "<<: *base", "{name: x,"])
def test_a_skills_key_fails_and_names_the_line(tmp_path, capsys, key):
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "a.md").write_text(f"---\nname: a\n{key}\n---\nbody\n")
    assert lint.main([str(tmp_path)]) == 1
    assert "a.md:3" in capsys.readouterr().err


def test_an_unreadable_agent_file_fails(tmp_path):
    (tmp_path / "a.md").write_bytes(b"---\n\xff\xfe\n---\n")
    assert lint.main([str(tmp_path)]) == 1


def test_the_body_other_keys_and_a_missing_directory_pass(tmp_path):
    (tmp_path / "a.md").write_text("---\ndescription: uses skills: none\ntools: \"a\\\\b\"\n"
                                     "notes: |\n  ? odd\n  &x y\n---\nskills: x\n")
    (tmp_path / "b.md").write_text("skills: prose without frontmatter\n")
    assert lint.main([str(tmp_path), str(tmp_path / "absent")]) == 0
