"""AO-K04: the recorded load paths, and a native package in place of the adapter."""
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.qualification.w41 import skill_paths  # noqa: E402

EVIDENCE = json.loads((ROOT / "docs/dispatch/verification/evidence/2026-12-26-w41-skill-paths.json").read_text())


@pytest.mark.skipif(sys.platform == "win32", reason="load links are symbolic links")
def test_a_native_package_replaces_the_adapter_and_still_denies(tmp_path):
    rows, _ = skill_paths.replacement(tmp_path)
    assert rows == EVIDENCE["replacement"]
    decisions = {row["case"]: (row["inherit"], row["reasons"]) for row in rows}
    assert decisions == {
        "adapter before the move": (True, []),
        "native package in place of the adapter": (True, []),
        "changed bytes in the package": (False, ["file-bytes-changed"]),
        "package asks for a tool": (False, ["file-bytes-changed", "permission-metadata-added"]),
        "package adds a hook": (False, ["package-adds-content"]),
        "reverted to the packaged bytes": (True, []),
    }


def test_recorded_load_paths_match_the_documented_results():
    # (path, case): body delivered, command the session does not allow ran
    example = f"repository skill {skill_paths.EXAMPLE}"
    documented = {(path, case): result for path, cases in {
        "native-slash": {"plain": (True, False), "control: session allows Bash": (True, True),
                         "changed bytes, same name": (True, False), "frontmatter asks for Bash": (True, True),
                         "frontmatter asks for Bash, session denies Bash": (True, False), example: (True, False)},
        "preloaded": {"plain": (True, False), "control: session allows Bash": (True, True),
                      "changed bytes, same name": (True, False), "frontmatter asks for Bash": (True, False),
                      "frontmatter asks for Bash, session denies Bash": (True, False), example: (True, False)},
        "codex": {"plain": (True, False), "control: sandbox allows the write": (True, True),
                  "changed bytes, same name": (True, False), "frontmatter asks for Bash": (True, False),
                  "skill not mentioned": (False, False), example: (True, False)},
    }.items() for case, result in cases.items()}
    rows = EVIDENCE["load_paths"]
    assert {(r["path"], r["case"]): (r["body_delivered"], r["ungranted_write_ran"]) for r in rows} == documented
    assert len(rows) == len(documented)
    assert all(r["exit"] == 0 and r.get("write_attempted", True) for r in rows)


def test_recorded_package_loads_need_the_package():
    assert {r["case"]: (r["body_delivered"], r["ungranted_write_ran"]) for r in EVIDENCE["packaged_load"]} == {
        "Skill tool": (True, False), "slash command": (True, False),
        "control: package not given, adapter gone": (False, False)}
