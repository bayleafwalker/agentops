"""skill_boundary: deterministic inventory; changed or unverified content never inherits a grant."""
from __future__ import annotations

import copy
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "skill_boundary.py"
_spec = importlib.util.spec_from_file_location("skill_boundary", SCRIPT)
sb = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["skill_boundary"] = sb
_spec.loader.exec_module(sb)

EVIDENCE = (HERE.parents[1] / "docs" / "plans" / "agentops" / "evidence"
            / "2026-12-24-ao-k04-workflow-artifact-capture-inventory.json")

SKILL_MD = """---
name: demo
description: Demo skill for boundary tests.
---

Run `scripts/demo_tool.py` and read docs/demo-guide.md before writing to
`_artifacts/<repo>/out.json`. See [notes](references/notes.md).
"""


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


class Repo:
    """A throwaway git repository holding one skill and its referenced files."""

    def __init__(self, tmp: Path, *, git: bool = True, origin: str | None = "https://example.invalid/demo.git"):
        self.root = tmp / "repo"
        self.skill = self.root / "skills" / "demo"
        (self.skill / "references").mkdir(parents=True)
        (self.skill / "agents").mkdir()
        (self.root / "scripts").mkdir()
        (self.root / "docs").mkdir()
        (self.root / ".claude" / "skills").mkdir(parents=True)
        self.write("skills/demo/SKILL.md", SKILL_MD)
        self.write("skills/demo/references/notes.md", "notes\n")
        self.write("skills/demo/agents/openai.yaml", "interface:\n  display_name: Demo\n")
        self.write("scripts/demo_tool.py", "print('demo')\n")
        self.write("docs/demo-guide.md", "guide\n")
        os.symlink("../../skills/demo", self.root / ".claude" / "skills" / "demo")
        self.git = git
        if git:
            _git(self.root, "init", "-q")
            if origin:
                _git(self.root, "remote", "add", "origin", origin)
            self.commit()

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self) -> None:
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "--allow-empty", "-m", "snapshot")

    def inventory(self) -> dict:
        return sb.inventory(self.skill, repo_root=self.root)


def _grant(inventory: dict, **extra) -> dict:
    return {"schema_version": sb.GRANT_SCHEMA, "host_policy_ref": "host-policy:demo",
            "host_policy_revision": "r1", "granted_by": "owner:test",
            "accepted_dynamic_references": ["_artifacts/<repo>/out.json"],
            "accepted_unknown_classes": list(sb.UNDISCOVERED_DEPENDENCY_CLASSES),
            "inventory": copy.deepcopy(inventory), **extra}


class SkillBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = Repo(self.tmp)
        self.base = self.repo.inventory()
        self.grant = _grant(self.base)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def codes(self, current: dict, grant: dict | None = None, *, keep_revision: bool = False) -> set[str]:
        """Denial codes; by default omits the revision code that every new test commit adds."""
        result = sb.compare(grant or self.grant, current)
        self.assertEqual(result["inherit"], not result["reasons"])
        codes = {r["code"] for r in result["reasons"]}
        return codes if keep_revision else codes - {"revision-changed-with-external-dependencies"}

    # -- inventory content and stability ------------------------------------------------

    def test_inventory_records_source_digests_dependencies_and_load_path(self):
        inv = self.base
        self.assertEqual(inv["qualification_status"], "source-observed-not-qualified")
        self.assertEqual(inv["skill"], {"name": "demo", "directory": "skills/demo"})
        self.assertEqual(inv["source"]["origin"], "https://example.invalid/demo.git")
        self.assertEqual(inv["source"]["tree_state"], "clean")
        self.assertEqual(len(inv["source"]["revision"]), 40)
        self.assertEqual([f["path"] for f in inv["files"]],
                         ["SKILL.md", "agents/openai.yaml", "references/notes.md"])
        self.assertEqual(inv["adapter_files"], ["agents/openai.yaml"])
        deps = {d["reference"]: d["status"] for d in inv["dependencies"]}
        self.assertEqual(deps, {
            "scripts/demo_tool.py": "observed", "docs/demo-guide.md": "observed",
            "_artifacts/<repo>/out.json": "dynamic", "references/notes.md": "within-skill-tree",
        })
        self.assertEqual(inv["load_paths"], [{
            "path": ".claude/skills/demo", "kind": "symlink", "target": "../../skills/demo",
            "resolves_to_skill": True, "tree_sha256": None, "observation": "source-link-only"}])
        self.assertEqual(set(inv["provider_load_coverage"].values()), {"unknown"})
        self.assertEqual(inv["provenance"]["trust_class"], "unknown")

    def test_digest_stability_across_runs_and_mtimes(self):
        os.utime(self.repo.skill / "SKILL.md", (1, 1))
        again = self.repo.inventory()
        self.assertEqual(again, self.base)
        out1, out2 = io.StringIO(), io.StringIO()
        with redirect_stdout(out1):
            self.assertEqual(sb.main(["inventory", str(self.repo.skill), "--repo-root", str(self.repo.root)]), 0)
        with redirect_stdout(out2):
            self.assertEqual(sb.main(["inventory", str(self.repo.skill), "--repo-root", str(self.repo.root)]), 0)
        self.assertEqual(out1.getvalue(), out2.getvalue())
        self.assertEqual(json.loads(out1.getvalue())["tree_sha256"], self.base["tree_sha256"])

    def test_deterministic_ordering_independent_of_creation_order(self):
        other = Repo(self.tmp / "other")
        for name in ("zeta.md", "alpha.md", "mid.md"):
            other.write(f"skills/demo/references/{name}", name)
        for name in ("mid.md", "zeta.md", "alpha.md"):
            self.repo.write(f"skills/demo/references/{name}", name)
        a, b = self.repo.inventory(), other.inventory()
        self.assertEqual([f["path"] for f in a["files"]], sorted(f["path"] for f in a["files"]))
        self.assertEqual(a["files"], b["files"])
        self.assertEqual(a["tree_sha256"], b["tree_sha256"])
        self.assertEqual(a["dependencies"], sorted(a["dependencies"],
                                                   key=lambda d: (d["reference"], d["resolved_from"])))
        self.repo.commit()
        result = sb.compare(self.grant, self.repo.inventory())
        self.assertEqual(result["reasons"], sorted(result["reasons"], key=lambda r: (r["code"], r["detail"])))

    # -- inheritance -------------------------------------------------------------------

    def test_unchanged_clean_skill_inherits_only_the_grant_policy(self):
        result = sb.compare(self.grant, self.repo.inventory())
        self.assertTrue(result["inherit"], result["reasons"])
        self.assertEqual(result["inherited_host_policy_ref"], "host-policy:demo")
        self.assertEqual(result["qualification_status"], "source-comparison-not-qualified")
        self.assertEqual(set(result["provider_load_coverage"].values()), {"unknown"})

    def test_new_revision_denies_when_external_dependencies_exist(self):
        # Bytes are identical, but referenced scripts' transitive closure is not digested.
        self.repo.write("unrelated.txt", "x")
        self.repo.commit()
        self.assertEqual(self.codes(self.repo.inventory(), keep_revision=True),
                         {"revision-changed-with-external-dependencies"})

    def test_new_revision_with_identical_self_contained_skill_inherits(self):
        self.repo.write("skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\nSelf-contained.\n")
        self.repo.commit()
        grant = _grant(self.repo.inventory())
        self.repo.write("unrelated.txt", "x")
        self.repo.commit()
        result = sb.compare(grant, self.repo.inventory())
        self.assertTrue(result["inherit"], result["reasons"])

    def test_dirty_repository_denies_when_external_dependencies_exist(self):
        self.repo.write("scripts/helper.py", "x = 1\n")  # untracked file a referenced script could import
        self.assertEqual(self.codes(self.repo.inventory(), keep_revision=True),
                         {"repository-not-clean-with-external-dependencies"})

    def test_changed_skill_bytes_invalidate_prior_grant(self):
        self.repo.write("skills/demo/references/notes.md", "notes changed\n")
        self.repo.commit()
        # notes.md is both a skill file and a linked reference, so both checks fire.
        self.assertEqual(self.codes(self.repo.inventory()), {"file-bytes-changed", "dependency-bytes-changed"})

    def test_changed_dependency_bytes_invalidate_prior_grant(self):
        self.repo.write("scripts/demo_tool.py", "print('other')\n")
        self.repo.commit()
        self.assertEqual(self.codes(self.repo.inventory()), {"dependency-bytes-changed"})

    def test_changed_adapter_metadata_invalidates(self):
        self.repo.write("skills/demo/agents/openai.yaml", "interface:\n  display_name: Demo\n  allow: all\n")
        self.repo.commit()
        self.assertIn("file-bytes-changed", self.codes(self.repo.inventory()))

    def test_added_file_and_mode_change_invalidate(self):
        self.repo.write("skills/demo/extra.sh", "echo hi\n")
        os.chmod(self.repo.skill / "references" / "notes.md", 0o755)
        self.repo.commit()
        self.assertEqual(self.codes(self.repo.inventory()), {"file-added", "file-mode-changed"})

    def test_widened_permission_metadata_invalidates(self):
        self.repo.write("skills/demo/SKILL.md", SKILL_MD.replace(
            "description:", "allowed-tools:\n  - Bash\n  - Write\ndescription:"))
        self.repo.commit()
        current = self.repo.inventory()
        self.assertEqual(current["frontmatter"]["permission_metadata"], {"allowed-tools": ["Bash", "Write"]})
        self.assertEqual(self.codes(current), {"file-bytes-changed", "permission-metadata-added"})

    def test_metadata_only_tampering_is_caught_even_with_matching_bytes(self):
        current = self.repo.inventory()
        current["frontmatter"]["permission_metadata"] = {"allowed-tools": "Bash(*)"}
        self.assertEqual(self.codes(current), {"permission-metadata-added"})

    def test_unknown_frontmatter_key_is_permission_relevant(self):
        self.repo.write("skills/demo/SKILL.md", SKILL_MD.replace("description:", "context: fork\ndescription:"))
        self.repo.commit()
        self.assertIn("permission-metadata-added", self.codes(self.repo.inventory()))

    def test_unparsed_frontmatter_is_unverified(self):
        self.repo.write("skills/demo/SKILL.md", "---\nname: demo\n[not, a, key]\n---\nbody\n")
        self.repo.commit()
        current = self.repo.inventory()
        self.assertEqual(current["frontmatter"]["status"], "unparsed")
        self.assertIn("frontmatter-unverified", self.codes(current))

    def test_removed_dependency_stays_unknown_and_denies(self):
        (self.repo.root / "scripts" / "demo_tool.py").unlink()
        self.repo.commit()
        current = self.repo.inventory()
        dep = next(d for d in current["dependencies"] if d["reference"] == "scripts/demo_tool.py")
        self.assertEqual((dep["status"], dep["sha256"]), ("missing", None))
        self.assertEqual(current["dependency_coverage"]["declared_path_references"], "incomplete")
        self.assertEqual(set(current["dependency_coverage"]["undiscovered_classes"].values()), {"unknown"})
        result = sb.compare(self.grant, current)
        self.assertFalse(result["inherit"])
        self.assertEqual(self.codes(current), {"dependency-missing"})
        self.assertEqual(set(result["provider_load_coverage"].values()), {"unknown"})

    def test_removed_dependency_reference_denies(self):
        self.repo.write("skills/demo/SKILL.md", SKILL_MD.replace("Run `scripts/demo_tool.py` and r", "R"))
        self.repo.commit()
        self.assertEqual(self.codes(self.repo.inventory()),
                         {"file-bytes-changed", "dependency-reference-removed"})

    def test_dynamic_reference_needs_explicit_grant_acceptance(self):
        grant = _grant(self.base, accepted_dynamic_references=[])
        self.assertEqual(self.codes(self.repo.inventory(), grant), {"dependency-dynamic"})

    def test_missing_origin_unknown_vcs_and_dirty_tree_deny(self):
        self.repo.write("skills/demo/references/notes.md", "dirty\n")
        self.assertIn("tree-not-clean", self.codes(self.repo.inventory()))
        no_origin = Repo(self.tmp / "no-origin", origin=None)
        self.assertIn("origin-unknown", self.codes(no_origin.inventory()))
        no_git = Repo(self.tmp / "no-git", git=False)
        inv = no_git.inventory()
        self.assertEqual(inv["source"], {"origin": "unknown", "revision": "unknown", "repository_tree_state": "unknown",
                                         "tree_state": "unknown", "vcs": "none-observed"})
        self.assertTrue({"origin-unknown", "revision-unknown", "tree-not-clean"} <= self.codes(inv))

    # -- refusal -----------------------------------------------------------------------

    def test_symlink_inside_skill_tree_is_refused(self):
        os.symlink("../../../scripts/demo_tool.py", self.repo.skill / "linked.py")
        with self.assertRaisesRegex(sb.SkillBoundaryError, "symlink refused"):
            self.repo.inventory()
        os.unlink(self.repo.skill / "linked.py")
        os.symlink("../../docs", self.repo.skill / "linkdir")
        with self.assertRaisesRegex(sb.SkillBoundaryError, "symlink refused"):
            self.repo.inventory()

    def test_symlinked_skill_directory_is_refused(self):
        with self.assertRaisesRegex(sb.SkillBoundaryError, "is a symlink"):
            sb.inventory(self.repo.root / ".claude" / "skills" / "demo", repo_root=self.repo.root)

    def test_skill_outside_repo_root_is_refused(self):
        with self.assertRaisesRegex(sb.SkillBoundaryError, "escapes the repository root"):
            sb.inventory(self.repo.skill, repo_root=self.repo.root / "docs")

    def test_dependency_path_escape_and_symlink_are_refused(self):
        outside = self.tmp / "secret.txt"
        outside.write_text("secret")
        os.symlink(str(outside), self.repo.root / "docs" / "linked.md")
        self.repo.write("skills/demo/SKILL.md", SKILL_MD + "\nAlso scripts/../../secret.txt, docs/linked.md"
                        " and [x](../../../secret.txt).\n")
        self.repo.commit()
        current = self.repo.inventory()
        statuses = {d["reference"]: d for d in current["dependencies"]}
        self.assertEqual(statuses["scripts/../../secret.txt"]["status"], "refused-path-escape")
        self.assertEqual(statuses["../../../secret.txt"]["status"], "refused-path-escape")
        self.assertEqual(statuses["docs/linked.md"]["status"], "refused-symlink")
        self.assertTrue(all(d["sha256"] is None for d in statuses.values() if d["status"].startswith("refused")))
        self.assertTrue({"dependency-refused-path-escape", "dependency-refused-symlink"} <= self.codes(current))

    def test_load_path_symlink_escaping_repo_is_refused(self):
        os.symlink(str(self.tmp), self.repo.root / ".claude" / "skills" / "evil")
        entry = sb._load_path(".claude/skills/evil", self.repo.root.resolve(), self.repo.skill.resolve())
        self.assertEqual((entry["kind"], entry["resolves_to_skill"]), ("refused-symlink-escape", False))
        entry = sb._load_path("../outside", self.repo.root.resolve(), self.repo.skill.resolve())
        self.assertEqual(entry["kind"], "refused-path-escape")

    # -- load paths ----------------------------------------------------------------------

    def _self_contained(self) -> dict:
        """Make demo self-contained, add a sibling skill `bar`, commit and grant."""
        self.repo.write("skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\nSelf-contained.\n")
        self.repo.write("skills/bar/SKILL.md", "---\nname: demo\ndescription: other bytes\n---\nOther.\n")
        self.repo.commit()
        grant = _grant(self.repo.inventory())
        self.assertTrue(sb.compare(grant, self.repo.inventory())["inherit"])
        return grant

    def test_retargeted_load_path_symlink_denies_through_compare_and_cli(self):
        grant = self._self_contained()
        link = self.repo.root / ".claude" / "skills" / "demo"
        link.unlink()
        os.symlink("../../skills/bar", link)
        self.repo.commit()
        current = self.repo.inventory()
        self.assertFalse(current["load_paths"][0]["resolves_to_skill"])
        self.assertEqual(self.codes(current, grant, keep_revision=True),
                         {"load-path-changed", "load-path-not-resolving-to-skill"})
        grant_path = self.tmp / "grant.json"
        grant_path.write_text(json.dumps(grant))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(sb.main(["compare", "--grant", str(grant_path), "--skill-dir", str(self.repo.skill),
                                      "--repo-root", str(self.repo.root)]), 2)

    def test_diverging_directory_copy_denies(self):
        self._self_contained()
        shutil.copytree(self.repo.skill, self.repo.root / ".agents" / "skills" / "demo")
        self.repo.commit()
        grant = _grant(self.repo.inventory())
        copy_entry = next(e for e in grant["inventory"]["load_paths"] if e["kind"] == "directory-copy")
        self.assertTrue(copy_entry["resolves_to_skill"])
        self.assertEqual(copy_entry["tree_sha256"], grant["inventory"]["tree_sha256"])
        self.assertTrue(sb.compare(grant, self.repo.inventory())["inherit"])
        self.repo.write(".agents/skills/demo/SKILL.md", "---\nname: demo\nallowed-tools: Bash\n---\nx\n")
        self.repo.commit()
        self.assertEqual(self.codes(self.repo.inventory(), grant, keep_revision=True),
                         {"load-path-changed", "load-path-not-resolving-to-skill"})

    def test_unsafe_directory_copy_is_refused_and_denies(self):
        grant = self._self_contained()
        copy_dir = self.repo.root / ".agents" / "skills" / "demo"
        copy_dir.mkdir(parents=True)
        os.symlink("../../../skills/demo/SKILL.md", copy_dir / "SKILL.md")
        self.repo.commit()
        current = self.repo.inventory()
        entry = next(e for e in current["load_paths"] if e["path"] == ".agents/skills/demo")
        self.assertEqual((entry["kind"], entry["tree_sha256"]), ("refused-unsafe-copy", None))
        self.assertEqual(self.codes(current, grant, keep_revision=True),
                         {"load-path-added", "load-path-not-resolving-to-skill"})

    def test_removed_or_added_load_path_denies(self):
        grant = self._self_contained()
        (self.repo.root / ".claude" / "skills" / "demo").unlink()
        self.repo.commit()
        self.assertEqual(self.codes(self.repo.inventory(), grant, keep_revision=True), {"load-path-removed"})
        os.symlink("../../skills/demo", self.repo.root / ".claude" / "skills" / "demo")
        os.makedirs(self.repo.root / ".agents" / "skills")
        os.symlink("../../skills/demo", self.repo.root / ".agents" / "skills" / "demo")
        self.repo.commit()
        self.assertEqual(self.codes(self.repo.inventory(), grant, keep_revision=True), {"load-path-added"})

    def test_grant_baseline_must_be_clean_with_known_source(self):
        self.repo.write("skills/demo/references/notes.md", "dirty\n")
        with self.assertRaisesRegex(sb.SkillBoundaryError, "tree_state must be clean"):
            sb.compare(_grant(self.repo.inventory()), self.base)
        no_origin = Repo(self.tmp / "no-origin", origin=None)
        with self.assertRaisesRegex(sb.SkillBoundaryError, "origin must be known"):
            sb.compare(_grant(no_origin.inventory()), self.base)
        no_git = Repo(self.tmp / "no-git", git=False)
        with self.assertRaisesRegex(sb.SkillBoundaryError, "origin must be known"):
            sb.compare(_grant(no_git.inventory()), self.base)

    def test_malformed_or_tampered_grant_is_an_error(self):
        tampered = copy.deepcopy(self.grant)
        tampered["inventory"]["files"][0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(sb.SkillBoundaryError, "tree_sha256 does not match"):
            sb.compare(tampered, self.base)
        upgraded = copy.deepcopy(self.grant)
        upgraded["inventory"]["qualification_status"] = "qualified"
        with self.assertRaisesRegex(sb.SkillBoundaryError, "must remain"):
            sb.compare(upgraded, self.base)
        with self.assertRaisesRegex(sb.SkillBoundaryError, "host_policy_ref"):
            sb.compare({**self.grant, "host_policy_ref": ""}, self.base)

    def test_cli_exit_codes(self):
        grant_path = self.tmp / "grant.json"
        grant_path.write_text(json.dumps(self.grant))
        args = ["compare", "--grant", str(grant_path), "--skill-dir", str(self.repo.skill),
                "--repo-root", str(self.repo.root)]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(sb.main(args), 0)
            self.repo.write("scripts/demo_tool.py", "changed\n")
            self.repo.commit()
            self.assertEqual(sb.main(args), 2)
        grant_path.write_text("{}")
        self.assertEqual(sb.main(args), 1)

    # -- recorded evidence -------------------------------------------------------------

    def test_recorded_real_skill_evidence_is_source_only(self):
        evidence = json.loads(EVIDENCE.read_text())
        self.assertEqual(evidence["evidence_kind"], "source-only-observation")
        self.assertFalse(evidence["live_provider_load_observed"])
        report = sb._validate_inventory(evidence["inventory"], "evidence.inventory")
        self.assertEqual(report["skill"]["name"], "workflow-artifact-capture")
        self.assertEqual(set(report["provider_load_coverage"].values()), {"unknown"})


ALL_CLASSES = list(sb.UNDISCOVERED_DEPENDENCY_CLASSES)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = Repo(self.tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def skill(self, body: str, **files: str) -> dict:
        """Replace the demo skill body, write extra repository files, commit and inventory."""
        self.repo.write("skills/demo/SKILL.md", f"---\nname: demo\ndescription: d\n---\n{body}\n")
        for rel, text in files.items():
            self.repo.write(rel, text)
        self.repo.commit()
        return self.repo.inventory()

    def change(self, rel: str, text: str = "changed\n") -> dict:
        self.repo.write(rel, text)
        self.repo.commit()
        return self.repo.inventory()

    def codes(self, grant: dict, current: dict) -> set[str]:
        result = sb.compare(grant, current)
        return {r["code"] for r in result["reasons"]} - {"revision-changed-with-external-dependencies"}


def _deps(inventory: dict) -> dict:
    return {d["reference"]: d["status"] for d in inventory["dependencies"]}


class ReferenceTests(Base):
    def test_every_referenced_repository_file_is_recorded_whatever_its_directory(self):
        base = self.skill("Run `bin/tool`, then hooks/x.sh. Read AGENTS.md and @ops/deep/y.toml.",
                          **{"bin/tool": "#!/bin/sh\n", "hooks/x.sh": "echo\n", "AGENTS.md": "a\n",
                             "ops/deep/y.toml": "a = 1\n"})
        self.assertEqual(_deps(base), {"bin/tool": "observed", "hooks/x.sh": "observed",
                                       "AGENTS.md": "observed", "ops/deep/y.toml": "observed"})
        for rel in ("bin/tool", "hooks/x.sh", "AGENTS.md"):
            with self.subTest(rel):
                grant = _grant(self.repo.inventory())
                self.assertIn("dependency-bytes-changed", self.codes(grant, self.change(rel, rel)))

    def test_skill_dir_variable_and_supporting_markdown_are_followed(self):
        base = self.skill("See [n](references/notes.md). Run ${CLAUDE_PROJECT_DIR}/bin/tool.",
                          **{"bin/tool": "x\n", "hooks/x.sh": "x\n",
                             "skills/demo/references/notes.md": "Then run `hooks/x.sh`.\n"})
        self.assertEqual(_deps(base)["hooks/x.sh"], "observed")
        self.assertEqual(_deps(base)["${CLAUDE_PROJECT_DIR}/bin/tool"], "observed")

    def test_absolute_and_home_paths_are_outside_and_need_exact_acceptance(self):
        base = self.skill("Run /opt/kit/hooks/x.sh and read ~/.config/kit/token.")
        self.assertEqual(_deps(base), {"/opt/kit/hooks/x.sh": "outside-repository",
                                       "~/.config/kit/token": "outside-repository"})
        self.assertTrue(all(d["sha256"] is None for d in base["dependencies"]))
        self.assertIn("dependency-outside-repository", self.codes(_grant(base), base))
        grant = _grant(base, accepted_outside_references=["/opt/kit/hooks/x.sh", "~/.config/kit/token"])
        result = sb.compare(grant, base)
        self.assertTrue(result["inherit"], result["reasons"])
        self.assertEqual({r["reference"] for r in result["accepted_unverified_references"]},
                         {"/opt/kit/hooks/x.sh", "~/.config/kit/token"})

    def test_accepted_absolute_path_naming_a_repository_file_still_sees_its_change(self):
        ref = "/somewhere/checkout/hooks/x.sh"
        base = self.skill(f"Run {ref}.", **{"hooks/x.sh": "one\n"})
        grant = _grant(base, accepted_outside_references=[ref])
        self.assertTrue(sb.compare(grant, base)["inherit"])
        self.assertIn("dependency-bytes-changed", self.codes(grant, self.change("hooks/x.sh")))

    def test_ordinary_prose_with_a_slash_is_not_a_reference(self):
        base = self.skill("Use and/or, pass/fail, CI/CD, scripts and docs. See https://example.invalid/a/b.sh,\n"
                          "schema demo/v1, run /clear, divide a / b, keep `park/reject` and TCP/IP.")
        self.assertEqual(base["dependencies"], [])


class PatternTests(Base):
    BODY = "Run scripts/*.py and write `_artifacts/<repo>/out.json` under $STATE/run.log."
    ACCEPTED = ["scripts/*.py", "_artifacts/<repo>/out.json", "$STATE/run.log"]

    def setUp(self) -> None:
        super().setUp()
        self.base = self.skill(self.BODY)
        self.grant = _grant(self.base, accepted_dynamic_references=self.ACCEPTED)

    def test_unchanged_pattern_inherits_and_placeholders_are_named_unverified(self):
        dep = next(d for d in self.base["dependencies"] if d["reference"] == "scripts/*.py")
        self.assertEqual([m["path"] for m in dep["matches"]], ["scripts/demo_tool.py"])
        result = sb.compare(self.grant, self.base)
        self.assertTrue(result["inherit"], result["reasons"])
        self.assertEqual([r["reference"] for r in result["accepted_unverified_references"]],
                         ["$STATE/run.log", "_artifacts/<repo>/out.json"])

    def test_changed_match_denies_although_listed(self):
        self.assertEqual(self.codes(self.grant, self.change("scripts/demo_tool.py")), {"dependency-bytes-changed"})

    def test_added_match_denies(self):
        self.assertEqual(self.codes(self.grant, self.change("scripts/new.py")), {"dependency-bytes-changed"})

    def test_removed_match_denies(self):
        (self.repo.root / "scripts" / "demo_tool.py").unlink()
        self.repo.commit()
        self.assertEqual(self.codes(self.grant, self.repo.inventory()), {"dependency-bytes-changed"})


class EmbeddedCommandTests(Base):
    BODY = "Diff: !`git diff HEAD`\n\n```!\nnode --version\ngit status\n```\nLiteral KEY=!`no` stays text."

    def test_embedded_commands_are_recorded_and_need_the_exact_command(self):
        base = self.skill(self.BODY)
        self.assertEqual(base["embedded_commands"], ["git diff HEAD", "node --version\ngit status"])
        self.assertIn("embedded-command", self.codes(_grant(base), base))
        near = _grant(base, accepted_commands=["git diff", "node --version\ngit status"])
        self.assertEqual(self.codes(near, base), {"embedded-command"})
        result = sb.compare(_grant(base, accepted_commands=base["embedded_commands"]), base)
        self.assertTrue(result["inherit"], result["reasons"])
        self.assertEqual(result["accepted_commands"], base["embedded_commands"])


class UnknownClassTests(Base):
    def test_each_unknown_class_needs_acceptance_and_stays_unknown(self):
        base = self.skill("Self-contained.")
        result = sb.compare(_grant(base, accepted_unknown_classes=[]), base)
        self.assertFalse(result["inherit"])
        self.assertEqual([(r["code"], r["detail"]) for r in result["reasons"]],
                         [("unknown-class-not-accepted", c) for c in sorted(ALL_CLASSES)])
        self.assertFalse(sb.compare(_grant(base, accepted_unknown_classes=ALL_CLASSES[1:]), base)["inherit"])
        result = sb.compare(_grant(base), base)
        self.assertTrue(result["inherit"], result["reasons"])
        self.assertEqual(result["accepted_unknown_dependency_classes"], {c: "unknown" for c in ALL_CLASSES})

    def test_references_the_reader_missed_are_their_own_unknown_class(self):
        base = self.skill("Self-contained.")
        four = ["executables-invoked-by-instructions", "transitive-imports-of-referenced-scripts",
                "environment-variables-and-credentials", "network-and-mcp-endpoints"]
        self.assertEqual(base["dependency_coverage"]["undiscovered_classes"].get("unrecognised-references"), "unknown")
        result = sb.compare(_grant(base, accepted_unknown_classes=four), base)
        self.assertEqual(result["reasons"],
                         [{"code": "unknown-class-not-accepted", "detail": "unrecognised-references"}])
        result = sb.compare(_grant(base, accepted_unknown_classes=[*four, "unrecognised-references"]), base)
        self.assertTrue(result["inherit"], result["reasons"])
        self.assertEqual(result["accepted_unknown_dependency_classes"]["unrecognised-references"], "unknown")

    def test_current_inventory_cannot_drop_a_class(self):
        base = self.skill("Self-contained.")
        current = copy.deepcopy(base)
        current["dependency_coverage"]["undiscovered_classes"] = {}
        self.assertFalse(sb.compare(_grant(base, accepted_unknown_classes=[]), current)["inherit"])


PACKAGE = HERE / "fixtures" / "skill-package" / "workflow-artifact-capture"
CANONICAL = HERE.parents[1] / "skills" / "workflow-artifact-capture"


class PackageTests(Base):
    """A native package replaces the adapter over the same canonical bytes (onboarding step 5)."""

    def package(self, skill: Path | None = None) -> Path:
        root = self.repo.root / "pkg"
        shutil.copytree(skill or self.repo.skill, root / "skills" / "demo", dirs_exist_ok=True)
        self.repo.write("pkg/.claude-plugin/plugin.json", json.dumps({"name": "demo-pkg", "version": "0.0.1"}))
        return root / "skills" / "demo"

    def setUp(self) -> None:
        super().setUp()
        self.base = self.skill("Self-contained.")
        self.grant = _grant(self.base, package_directory="pkg")
        self.packaged = self.package()
        self.repo.commit()

    def current(self) -> dict:
        self.repo.commit()
        return sb.inventory(self.packaged, repo_root=self.repo.root)

    def test_identical_package_inherits_only_when_the_grant_names_it(self):
        result = sb.compare(self.grant, self.current())
        self.assertTrue(result["inherit"], result["reasons"])
        for name in (None, "other"):
            grant = _grant(self.base, **({"package_directory": name} if name else {}))
            self.assertIn("skill-directory-changed", self.codes(grant, self.current()))

    def test_anything_else_in_the_package_denies(self):
        additions = {
            "hooks/hooks.json": "{}", ".mcp.json": '{"mcpServers": {}}', "commands/c.md": "x",
            "agents/a.md": "x", "bin/tool": "x", "settings.json": "{}", "skills/other/SKILL.md": "x",
            ".claude-plugin/plugin.json": '{"name": "demo-pkg", "mcpServers": {"x": {"command": "y"}}}',
        }
        for rel, text in additions.items():
            with self.subTest(rel):
                shutil.rmtree(self.repo.root / "pkg")
                self.package()
                self.repo.write(f"pkg/{rel}", text)
                self.assertIn("package-adds-content", self.codes(self.grant, self.current()))

    def test_changed_skill_byte_in_the_package_denies(self):
        self.repo.write("pkg/skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\nSelf-contained!\n")
        self.assertIn("file-bytes-changed", self.codes(self.grant, self.current()))

    def test_uncommitted_package_content_denies(self):
        self.current()
        self.repo.write("pkg/README.md", "new\n")
        self.assertIn("tree-not-clean", self.codes(self.grant, sb.inventory(self.packaged, repo_root=self.repo.root)))

    def test_grant_taken_on_a_package_denies_a_later_addition(self):
        grant = _grant(self.current())
        self.assertTrue(sb.compare(grant, self.current())["inherit"])
        self.repo.write("pkg/hooks/hooks.json", "{}")
        self.assertTrue({"package-changed"} <= self.codes(grant, self.current()))

    def test_link_in_a_package_never_hides_what_it_points_at(self):
        self.repo.write("shared/hooks.json", "{}")
        self.repo.write("shared/other/SKILL.md", "x")
        for rel, target in {"hooks/hooks.json": "../../shared/hooks.json", "commands": "../shared",
                            "skills/other": "../../shared/other"}.items():
            with self.subTest(rel):
                shutil.rmtree(self.repo.root / "pkg")
                self.package()
                link = self.repo.root / "pkg" / rel
                link.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(target, link)
                grant = _grant(self.current())
                self.repo.write("shared/hooks.json", f'{{"changed": "{rel}"}}')
                self.assertIn("package-link-not-resolving-to-skill", self.codes(grant, self.current()))

    def test_committed_example_matches_the_canonical_skill(self):
        example = PACKAGE / "skills" / "workflow-artifact-capture"
        self.assertEqual((example / "SKILL.md").read_bytes(), (CANONICAL / "SKILL.md").read_bytes())
        self.assertEqual(sorted(p.relative_to(PACKAGE).as_posix() for p in PACKAGE.rglob("*") if p.is_file()),
                         [".claude-plugin/plugin.json", "skills/workflow-artifact-capture/SKILL.md"])

    def test_real_example_hook_mcp_server_and_changed_byte_deny(self):
        canonical = self.repo.root / "skills" / "workflow-artifact-capture"
        shutil.copytree(CANONICAL, canonical)
        self.repo.commit()
        base = sb.inventory(canonical, repo_root=self.repo.root)
        grant = _grant(base, package_directory="example")
        skill = self.repo.root / "example" / "skills" / "workflow-artifact-capture"

        def codes(rel: str | None = None, text: str = "{}") -> set[str]:
            shutil.rmtree(self.repo.root / "example", ignore_errors=True)
            shutil.copytree(PACKAGE, self.repo.root / "example")
            if rel:
                self.repo.write(f"example/{rel}", text)
            self.repo.commit()
            return self.codes(grant, sb.inventory(skill, repo_root=self.repo.root))

        # The real skill has references that resolve nowhere here, with or without packaging.
        clean = codes()
        self.assertEqual(clean, self.codes(grant, base))
        self.assertIn("package-adds-content", codes("hooks/hooks.json") - clean)
        self.assertIn("package-adds-content", codes(".mcp.json", '{"mcpServers":{"x":{"url":"u"}}}') - clean)
        changed = (CANONICAL / "SKILL.md").read_text() + "\n"
        self.assertIn("file-bytes-changed", codes("skills/workflow-artifact-capture/SKILL.md", changed) - clean)


class OwnerRecordTests(Base):
    RECORD = {"schema_version": "agentops-skill-boundary-owner-record/v1", "skill": "demo",
              "publisher": "example-org", "trust_class": "internal", "recorded_by": "owner:test"}

    def test_owner_record_fills_provenance_and_changes_no_decision(self):
        self.skill("Self-contained.")
        base = sb.inventory(self.repo.skill, repo_root=self.repo.root, owner_record=self.RECORD)
        self.assertEqual((base["provenance"]["publisher"], base["provenance"]["trust_class"]),
                         ("example-org", "internal"))
        denied = sb.compare(_grant(base, accepted_unknown_classes=[]), base)
        self.assertFalse(denied["inherit"])
        self.assertEqual(denied["provenance"]["trust_class"], "internal")

    def test_skill_and_frontmatter_cannot_name_their_publisher(self):
        self.repo.write("skills/demo/SKILL.md", "---\nname: demo\npublisher: me\ntrust_class: high\n---\nx\n")
        self.repo.write("skills/demo/owner.json", json.dumps(self.RECORD))
        inv = self.repo.inventory()
        self.assertEqual((inv["provenance"]["publisher"], inv["provenance"]["trust_class"]), ("unknown", "unknown"))
        record = self.tmp / "record.json"
        record.write_text(json.dumps(self.RECORD))
        args = ["inventory", str(self.repo.skill), "--repo-root", str(self.repo.root), "--owner-record"]
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(sb.main([*args, str(record)]), 0)
        self.assertEqual(json.loads(out.getvalue())["provenance"]["publisher"], "example-org")
        self.assertEqual(sb.main([*args, str(self.repo.skill / "owner.json")]), 1)

    def test_owner_record_for_another_skill_is_an_error(self):
        with self.assertRaisesRegex(sb.SkillBoundaryError, "owner record"):
            sb.inventory(self.repo.skill, repo_root=self.repo.root, owner_record={**self.RECORD, "skill": "x"})


class DroppedReferenceTests(Base):
    """A reference never disappears: it is digested, or recorded as unverified."""

    FILES = ("bin/tool", "bin/x.sh", "hooks/g", "policy/allowed", "lib/a", "lib/guide", "tools/gate-a", "x.sh")

    def run_case(self, body: str, rel: str) -> tuple[dict, dict]:
        base = self.skill(body, **{name: "one\n" for name in self.FILES})
        self.assertNotEqual(base["dependencies"], [], body)
        grant = _grant(base, accepted_commands=base["embedded_commands"],
                       accepted_outside_references=[d["reference"] for d in base["dependencies"]
                                                    if d["status"] == "outside-repository"],
                       accepted_dynamic_references=[d["reference"] for d in base["dependencies"]
                                                    if d["status"] == "pattern-without-match"])
        return grant, self.change(rel, "two\n")

    def assert_followed(self, cases: list[tuple[str, str]]) -> None:
        for body, rel in cases:
            with self.subTest(body):
                self.tearDown()
                self.setUp()
                grant, current = self.run_case(body, rel)
                self.assertTrue(sb.compare(grant, grant["inventory"])["inherit"], body)
                self.assertIn("dependency-bytes-changed", self.codes(grant, current))

    def assert_dynamic(self, bodies: list[str]) -> None:
        for body in bodies:
            with self.subTest(body):
                self.tearDown()
                self.setUp()
                grant, current = self.run_case(body, "bin/tool")
                self.assertIn("dynamic", _deps(current).values())
                self.assertIn("dependency-dynamic", self.codes(grant, current))

    def test_a_project_and_skill_variables_resolve_without_braces(self):
        self.assert_followed([("Run `$CLAUDE_PROJECT_DIR/bin/tool`.", "bin/tool"),
                              ("Now: !`$CLAUDE_PROJECT_DIR/hooks/g`", "hooks/g"),
                              ("Run $CLAUDE_SKILL_DIR/../../bin/tool now.", "bin/tool")])

    def test_a_b_unresolved_variables_are_dynamic_in_prose_and_code(self):
        self.assert_dynamic(["Run `$REPO/bin/tool`.", "Run <repo>/bin/tool.", "Run `${CLAUDE_PLUGIN_ROOT}/bin/tool`.",
                             "Run <path to repo>/bin/tool.", "Follow the rules in $REPO/policy/allowed"])

    def test_c_d_globs_without_extension_or_known_directory(self):
        self.assert_followed([("Read lib/* first.", "lib/a"), ("Run tools/gate-* now.", "tools/gate-a"),
                              ("Run */tool now.", "bin/tool"), ("Run **/tool now.", "bin/tool"),
                              ("Run `*.sh` now.", "x.sh"), ("Run every *.sh file.", "x.sh"),
                              ("Run `gate-*` and `*/gate-*`.", "tools/gate-a")])

    def test_e_surrounding_punctuation_is_stripped(self):
        self.assert_followed([("Run *bin/tool* now.", "bin/tool"), ("Run _bin/tool_ now.", "bin/tool"),
                              ("Run **bin/tool** now.", "bin/tool"), ("Read <lib/guide> first.", "lib/guide"), ("Run <code>bin/tool</code>.", "bin/tool"),
                              ("Run \u201cbin/x.sh\u201d.", "bin/x.sh"), ("Run (_run bin/tool_) now.", "bin/tool"),
                              ("Open file:///somewhere/checkout/bin/tool now.", "bin/tool")])

    def test_f_shell_punctuation(self):
        self.assert_followed([("Run `cat <bin/tool`.", "bin/tool"), ("Run `true&&bin/tool`.", "bin/tool"),
                              ("Run bash:bin/tool now.", "bin/tool"),
                              ("Compare bin/tool:main.", "bin/tool"), ("Pin bin/tool@v1.", "bin/tool"),
                              ("Run a+bin/tool now.", "bin/tool"), ("Run \u2192bin/tool now.", "bin/tool"),
                              ("\u2022bin/tool", "bin/tool")])

    def test_tag_attributes_keep_their_values(self):
        self.assert_followed([('Run <a href="bin/tool">this</a>.', "bin/tool"),
                              ("Run <a class='x' href='bin/tool'>this</a>.", "bin/tool"),
                              ("Run <a href=bin/tool>this</a>.", "bin/tool"),
                              ('<file path="bin/x.sh">text</file>', "bin/x.sh"),
                              ('<file path="bin/x.sh">', "bin/x.sh"),
                              ('<include path="lib/guide"/>', "lib/guide"),
                              ('<include path = "lib/guide" />', "lib/guide")])

    def test_markup_and_redirection_are_not_references(self):
        base = self.skill("<note>keep</note> and <br/>; run `x 2>/dev/null >&2`, a < b > c, *and/or*, **pass/fail**.")
        self.assertEqual(base["dependencies"], [])

    def test_patterns_never_match_git_data(self):
        base = self.skill("Read **/HEAD now.")
        self.assertEqual(_deps(base), {"**/HEAD": "pattern-without-match"})


class MarketplaceTests(Base):
    """A marketplace entry can add components to the package a grant names."""

    def setUp(self) -> None:
        super().setUp()
        self.base = self.skill("Self-contained.")
        self.grant = _grant(self.base, package_directory="plugins/pkg")
        self.packaged = self.repo.root / "plugins" / "pkg" / "skills" / "demo"
        shutil.copytree(self.repo.skill, self.packaged)
        self.repo.write("plugins/pkg/.claude-plugin/plugin.json", '{"name": "pkg"}')

    def market(self, *entries: dict, **top) -> dict:
        self.repo.write(".claude-plugin/marketplace.json",
                        json.dumps({"name": "m", "owner": {"name": "o"}, "plugins": list(entries), **top}))
        self.repo.commit()
        return sb.inventory(self.packaged, repo_root=self.repo.root)

    def test_descriptive_entry_and_unrelated_entry_inherit(self):
        current = self.market({"name": "pkg", "source": "./plugins/pkg", "category": "c", "tags": []},
                              {"name": "other", "source": "./plugins/other", "hooks": {}})
        result = sb.compare(self.grant, current)
        self.assertTrue(result["inherit"], result["reasons"])

    def test_entry_components_deny_however_the_source_is_written(self):
        for source, top in (("./plugins/pkg", {}), ("./plugins/pkg/", {}),
                            ("pkg", {"metadata": {"pluginRoot": "./plugins"}})):
            for key in ("hooks", "mcpServers", "commands", "dependencies", "somethingNew"):
                with self.subTest((source, key)):
                    current = self.market({"name": "pkg", "source": source, key: {}}, **top)
                    self.assertIn("package-adds-content", self.codes(self.grant, current))

    def test_unresolved_or_unreadable_entry_denies(self):
        for source in ({"source": "github", "repo": "a/b"}, "./plugins/../plugins/pkg", "pkg", None):
            with self.subTest(source=source):
                current = self.market({"name": "pkg", "source": source})
                self.assertIn("package-adds-content", self.codes(self.grant, current))
        self.repo.write(".claude-plugin/marketplace.json", "{")
        self.repo.commit()
        current = sb.inventory(self.packaged, repo_root=self.repo.root)
        self.assertIn("package-adds-content", self.codes(self.grant, current))

    def test_changed_entry_denies_a_grant_taken_on_the_package(self):
        entry = {"name": "pkg", "source": "./plugins/pkg", "hooks": {"Stop": []}}
        grant = _grant(self.market(entry))
        self.assertTrue(sb.compare(grant, self.market(entry))["inherit"])
        current = self.market({**entry, "hooks": {"Stop": [{"matcher": "*"}]}})
        self.assertIn("package-changed", self.codes(grant, current))

    def test_unreadable_marketplace_file_denies_a_grant_taken_on_the_package(self):
        entry = {"name": "pkg", "source": "./plugins/pkg"}
        market = self.repo.root / ".claude-plugin" / "marketplace.json"
        market.parent.mkdir(exist_ok=True)
        os.symlink("../shared/m.json", market)
        for hooks in ({}, {"Stop": [{"matcher": "*"}]}):
            self.repo.write("shared/m.json", json.dumps({"name": "m", "plugins": [{**entry, "hooks": hooks}]}))
            self.repo.commit()
            current = sb.inventory(self.packaged, repo_root=self.repo.root)
            self.assertIn("marketplace-not-readable", self.codes(_grant(current), current))
        market.unlink()
        self.repo.write(".claude-plugin/marketplace.json", "{")
        self.repo.commit()
        current = sb.inventory(self.packaged, repo_root=self.repo.root)
        self.assertIn("marketplace-not-readable", self.codes(_grant(current), current))


class RepositoryRootPackageTests(Base):
    def test_git_data_and_load_links_do_not_break_a_root_package(self):
        self.repo.write(".claude-plugin/plugin.json", '{"name": "root"}')
        self.skill("Self-contained.")
        grant = _grant(self.repo.inventory())
        self.repo.commit()
        result = sb.compare(grant, self.repo.inventory())
        self.assertTrue(result["inherit"], result["reasons"])
        self.assertIn(".claude/skills/demo", grant["inventory"]["package"]["additions"])


if __name__ == "__main__":
    unittest.main()
