"""The EC-01 inventory checker refuses each gap it exists to refuse."""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import estate_interfaces as inventory  # noqa: E402


@pytest.fixture(scope="module")
def committed() -> dict:
    return json.loads(inventory.INVENTORY.read_text())


@pytest.fixture
def data(committed) -> dict:
    return copy.deepcopy(committed)


def pick(data: dict, disposition: str) -> dict:
    return next(b for b in data["boundaries"] if b["disposition"] == disposition
                and b["consumers"].get("known"))


def with_private(data: dict) -> dict:
    """The committed document lists no private repository, so the refusals get one here."""
    data["repositories"].append({"name": "vuoro-cloud", "owner": "vuoro-cloud", "visibility": "private",
                                 "revision": inventory.PRIVATELY,
                                 "published_in": "docs/plans/agentops/2026-10-18-estate-contract-rewrite.md"})
    row = copy.deepcopy(pick(data, "retain"))
    row.update(id="vuoro-cloud:x", repository="vuoro-cloud", prior_records=[])
    row["source"] = {"revision": inventory.PRIVATELY, "evidence": [{"document": "README.md"}]}
    data["boundaries"].append(row)
    data["counts"] = inventory.counts(data)
    assert inventory.check(data) == []
    return data


def refused(data: dict, text: str) -> bool:
    return any(text in line for line in inventory.check(data))


def test_the_committed_inventory_and_summary_pass():
    assert inventory.main([]) == 0


@pytest.mark.parametrize("change, expected", [
    (lambda b: b.update(owner="owner-unconfirmed"), "no owner"),
    (lambda b: b.pop("owner"), "missing field owner"),
    (lambda b: b.update(disposition="unassigned"), "no disposition"),
    (lambda b: b["source"].update(evidence=[]), "no evidence"),
    (lambda b: b["source"]["evidence"][0].update(document="docs/gone.md"), "does not exist"),
    (lambda b: b.pop("retention"), "missing field retention"),
    (lambda b: b["source"].update(revision="0" * 40), "source revision differs"),
    (lambda b: b.update(live_observation={"state": "observed"}), "must cite a recorded observation"),
    (lambda b: b["consumers"].update(population="probably"), "consumer population must be"),
    (lambda b: b.update(implementation_item="later"), "no implementation item"),
    (lambda b: b["consumers"]["known"][0].update(migration_owner="someone"), "has no migration owner item"),
    (lambda b: b["cutover"].update(rollback=""), "cutover has no rollback"),
    (lambda b: b["cutover"].pop("one_writer_rule"), "cutover has no one_writer_rule"),
    (lambda b: b["cutover"].update(shim_expiry="tbd"), "cutover has no shim_expiry"),
])
def test_an_incomplete_migrating_boundary_is_refused(data, change, expected):
    change(pick(data, "migrate"))
    assert refused(data, expected)


@pytest.mark.parametrize("population", ["unknown", "source-search-only"])
def test_retire_needs_known_consumers(data, population):
    entry = pick(data, "adapt")
    entry.update(disposition="retire")
    entry["consumers"]["population"] = population
    assert refused(data, "retire refused")


@pytest.mark.parametrize("field, expected", [("owner", "no owner"), ("rationale", "no rationale")])
def test_a_retained_boundary_needs_owner_and_rationale(data, field, expected):
    pick(data, "retain")[field] = ""
    assert refused(data, expected)


def test_a_repository_without_boundary_or_reason_is_refused(data):
    data["repositories"].append({"name": "new-tool", "owner": "new-tool", "visibility": "public",
                                 "revision": "a" * 40})
    assert refused(data, "new-tool: no boundary")


def test_an_earlier_record_cannot_drop_out(data):
    for boundary in data["boundaries"]:
        boundary["prior_records"] = [r for r in boundary["prior_records"] if r != "cli:flowlab:flowlab"]
    assert refused(data, "cli:flowlab:flowlab: earlier EC-01 record not claimed")


def test_stale_counts_are_refused(data):
    data["counts"]["boundaries"] += 1
    assert refused(data, "counts are stale")


def test_private_repositories_carry_no_source_detail(data):
    with_private(data)
    boundary = next(b for b in data["boundaries"] if b["source"]["revision"] == inventory.PRIVATELY)
    boundary["source"]["evidence"].append({"path": "src/x.py", "sha256": "0" * 64})
    assert refused(data, "belongs in the companion")


def test_an_unpublished_private_name_is_refused(data):
    data["repositories"].append({"name": "never-published-name", "owner": "x", "visibility": "private",
                                 "revision": inventory.PRIVATELY, "published_in": "README.md",
                                 "no_interface_reason": "none"})
    assert refused(data, "does not already name it")


def repository(path: Path, files: dict[str, str]) -> str:
    path.mkdir(parents=True)
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    run = ["git", "-C", str(path), "-c", "user.name=T", "-c", "user.email=t@example.invalid"]
    subprocess.run([*run, "init", "-q"], check=True)
    subprocess.run([*run, "add", "-A"], check=True)
    subprocess.run([*run, "commit", "-qm", "x"], check=True)
    return subprocess.check_output([*run, "rev-parse", "HEAD"], text=True).strip()


def options(**given):
    return type("Options", (), {"discover": None, "forge_list": None, "verify_source": None,
                                "current": False, **given})()


def test_a_discovered_repository_must_be_listed(data, tmp_path):
    data["derived_checkouts"] = {"_artifacts": "Artifact sets."}
    repository(tmp_path / "agentops", {"a": "1"})
    assert inventory.compare(data, None, options(discover=tmp_path))[0] == []
    repository(tmp_path / "group" / "surprise", {"a": "1"})
    repository(tmp_path / "_artifacts" / "copy", {"a": "1"})
    bad, _ = inventory.compare(data, None, options(discover=tmp_path))
    assert len(bad) == 1 and "surprise is missing from the inventory" in bad[0]


def test_a_work_tree_counts_as_its_main_repository(data, tmp_path):
    repository(tmp_path / "agentops", {"a": "1"})
    subprocess.run(["git", "-C", str(tmp_path / "agentops"), "worktree", "add", "-q",
                    str(tmp_path / "odd-name")], check=True, capture_output=True)
    assert inventory.compare(data, None, options(discover=tmp_path))[0] == []


def test_the_forge_list_finds_missing_and_misfiled_repositories(data, tmp_path):
    listing = tmp_path / "forge.json"
    listing.write_text(json.dumps([{"name": "agentops", "visibility": "PRIVATE"},
                                   {"name": "surprise", "visibility": "PUBLIC"},
                                   {"name": "vuoro", "visibility": "PUBLIC"}]))
    bad, _ = inventory.compare(data, None, options(forge_list=listing))
    assert len(bad) == 2
    assert "agentops: recorded as public, the forge says private" in bad[0]
    assert "surprise is missing" in bad[1]


def test_source_must_match_and_every_interface_must_be_covered(tmp_path):
    files = {"pyproject.toml": "[project]\nname='t'\n[project.scripts]\ntool='t:main'\n",
             "t/api.py": "app = FastAPI()\n", "scripts/job.sh": "true\n", "tests/test_x.py": "FastAPI()\n",
             "api/thing.proto": "syntax='proto3';\n"}
    revision = repository(tmp_path / "t", files)
    digest = hashlib.sha256(files["t/api.py"].encode()).hexdigest()
    repo = {"name": "t", "revision": revision}
    boundary = {"id": "t:api", "repository": "t",
                "source": {"covers": ["entry:tool", "t/*", "scripts/*", "api/*"],
                           "evidence": [{"path": "t/api.py", "sha256": digest}]}}
    document = {"boundaries": [boundary]}

    def problems():
        return inventory.verify(document, repo, tmp_path / "t", False)

    assert problems() == []
    for pattern, signal in [("entry:tool", "entry:tool"), ("t/*", "t/api.py"),
                            ("scripts/*", "scripts/job.sh"), ("api/*", "api/thing.proto")]:
        boundary["source"]["covers"].remove(pattern)
        assert problems() == [f"t: {signal} is a machine interface no boundary covers"]
        boundary["source"]["covers"].append(pattern)
    boundary["source"]["covers"].append("gone/*")
    assert inventory.verify(document, repo, tmp_path / "t", True) == []
    assert "matches nothing" in problems()[0]
    boundary["source"]["covers"].pop()
    boundary["source"]["evidence"][0]["sha256"] = "0" * 64
    assert "does not match its recorded SHA-256" in problems()[0]


def test_the_companion_must_match_the_withheld_count(data):
    companion = {"schema": inventory.SCHEMA, "boundaries": [], "repositories": [
        {"name": "hidden", "owner": "x", "visibility": "private", "revision": "a" * 40,
         "no_interface_reason": "nothing"}]}
    assert any("withholds" in line for line in inventory.check(data, companion=companion))


def test_source_detail_about_a_private_repository_is_refused(data):
    with_private(data)
    private = next(r["name"] for r in data["repositories"] if r["visibility"] == "private")
    family = next(b for b in data["boundaries"] if b.get("members"))
    family["members"].append({"repository": private, "owner": private, "covers": ["path:x/*"], "count": 1})
    assert refused(data, "is private; record it in the companion")


def test_a_private_name_inside_a_longer_name_is_not_published(data, tmp_path):
    with_private(data)
    private = next(r for r in data["repositories"] if r["visibility"] == "private")
    document = tmp_path / "names.md"
    document.write_text(f"{private['name']}-template")
    private["published_in"] = str(document)
    assert refused(data, f"{private['name']}: private, and published_in does not already name it")
