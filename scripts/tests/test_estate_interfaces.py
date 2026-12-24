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
                                 "forge": "github", "revision": "a" * 40})
    assert refused(data, "new-tool: no boundary")


def test_an_observed_state_must_cite_an_observation(data):
    whole = complete_with(data)
    whole["boundaries"][0]["live_observation"] = {"state": "observed"}
    assert any("must cite a recorded observation" in line for line in inventory.check(whole, complete=True))


def test_an_earlier_record_cannot_drop_out(data):
    for boundary in data["boundaries"]:
        boundary["prior_records"] = [r for r in boundary["prior_records"] if r != "cli:flowlab:flowlab"]
    assert refused(data, "cli:flowlab:flowlab: earlier EC-01 record not claimed")


def test_stale_counts_are_refused(data):
    data["counts"]["boundaries"] += 1
    assert refused(data, "counts are stale")


def complete_with(data: dict, *repositories: dict) -> dict:
    """A complete inventory: the committed public rows plus the given repositories."""
    whole = copy.deepcopy(data)
    whole.pop("withheld")
    whole["observations"] = {}
    template = pick(whole, "retain")
    for repo in repositories:
        whole["repositories"].append({"owner": repo["name"], "revision": "a" * 40, **repo})
        row = copy.deepcopy(template)
        row.update(id=f"{repo['name']}:api", repository=repo["name"], prior_records=[])
        row["source"] = {"revision": "a" * 40, "evidence": [{"path": "src/api.py", "sha256": "0" * 64}]}
        whole["boundaries"].append(row)
    return whole


def forge_of(data: dict) -> set[str]:
    return {inventory.forge_name(r) for r in data["repositories"]}


def test_publishing_withholds_everything_the_forge_does_not_confirm(data):
    whole = complete_with(
        data,
        {"name": "declared-private", "visibility": "private", "forge": "github"},
        {"name": "says-public", "visibility": "public", "forge": "github"},
        {"name": "on-forgejo", "visibility": "public", "forge": "forgejo"},
        {"name": "same-name", "visibility": "public", "forge": "forgejo"})
    public = inventory.publish(whole, forge_of(data) | {"same-name"})
    text = json.dumps(public) + inventory.render(public)
    for name in ("declared-private", "says-public", "on-forgejo", "same-name"):
        assert name not in text
    assert public["withheld"]["repositories"] == 4
    assert public["withheld"]["boundaries"] == 4


def test_a_private_row_in_the_public_document_stops_the_write(data):
    whole = complete_with(data, {"name": "hidden", "visibility": "private", "forge": "github"})
    leaked = copy.deepcopy(data)
    leaked["repositories"].append(whole["repositories"][-1])
    leaked["boundaries"].append(whole["boundaries"][-1])
    problems = inventory.guard(leaked, whole, forge_of(data))
    assert any("hidden: the forge does not confirm it is public" in line for line in problems)
    assert any("hidden:api" in line for line in problems)


def test_publish_command_writes_nothing_when_refused(data, tmp_path, monkeypatch):
    whole = complete_with(data, {"name": "hidden", "visibility": "private", "forge": "github"})
    next(b for b in whole["boundaries"] if b["repository"] == "vuoro")["rationale"] = "Called by hidden."
    source, target = tmp_path / "complete.json", tmp_path / "public.json"
    source.write_text(json.dumps(whole))
    target.write_text("before")
    monkeypatch.setattr(inventory, "forge_public", lambda: forge_of(data))
    assert inventory.main([str(target), "--complete", str(source), "--publish"]) == 1
    assert target.read_text() == "before"
    assert not target.with_suffix(".md").exists()


def test_an_unreachable_forge_publishes_nothing(data, tmp_path, monkeypatch):
    source, target = tmp_path / "complete.json", tmp_path / "public.json"
    source.write_text(json.dumps(complete_with(data)))

    def unreachable():
        raise OSError("no route")
    monkeypatch.setattr(inventory, "forge_public", unreachable)
    assert inventory.main([str(target), "--complete", str(source), "--publish"]) == 1
    assert not target.exists()


def test_consumers_and_members_from_private_sources_are_dropped(data):
    whole = complete_with(data, {"name": "hidden", "visibility": "private", "forge": "github"})
    entry = pick(whole, "adapt")
    kept = len(entry["consumers"]["known"])
    entry["consumers"]["known"] += [
        {"name": "x", "kind": "source", "evidence": "hidden:src/a.py", "migration_owner": "vuoro#1"},
        {"name": "y", "kind": "observed", "evidence": "a-host-listing", "migration_owner": "vuoro#1"},
        {"name": "z", "kind": "source", "evidence": "vuoro:a.py; hidden:b.py", "migration_owner": "vuoro#1"}]
    family = next(b for b in whole["boundaries"] if b.get("members"))
    members = len(family["members"])
    family["members"].append({"repository": "hidden", "owner": "hidden", "covers": ["x/*"]})
    public = inventory.publish(whole, forge_of(data))
    published = {b["id"]: b for b in public["boundaries"]}
    assert len(published[entry["id"]]["consumers"]["known"]) == kept
    assert len(published[family["id"]]["members"]) == members
    assert public["withheld"]["consumer_groups"] == 3


@pytest.mark.parametrize("change, expected", [
    (lambda d: d["repositories"][0].update(forge="forgejo"), "only public GitHub repositories"),
    (lambda d: d["repositories"][0].update(visibility="private"), "only public GitHub repositories"),
    (lambda d: d.update(observations={"x": {"result": "y"}}), "live observations belong in the complete"),
    (lambda d: d["boundaries"][0].update(live_observation={"state": "observed"}), "live observations belong"),
    (lambda d: d["boundaries"][0].update(supported_versions="1.2 on the devbox"), "describes what runs"),
    (lambda d: pick(d, "adapt")["consumers"]["known"][0].update(kind="observed"), "consumer evidence must"),
    (lambda d: pick(d, "adapt")["consumers"]["known"][0].update(evidence="gone:x.py"), "consumer evidence must"),
    (lambda d: d.pop("withheld"), "must count what it withholds"),
])
def test_the_committed_document_refuses_private_detail_without_the_forge(data, change, expected):
    change(data)
    assert refused(data, expected)


def test_overrides_replace_private_wording(data):
    whole = complete_with(data)
    entry = pick(whole, "retain")
    entry["supported_versions"] = "3 on the workstation"
    assert inventory.guard(inventory.publish(whole, forge_of(data)), whole, forge_of(data))
    entry["public"] = {"supported_versions": "unknown"}
    public = inventory.publish(whole, forge_of(data))
    assert inventory.guard(public, whole, forge_of(data)) == []
    assert "public" not in next(b for b in public["boundaries"] if b["id"] == entry["id"])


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
    assert inventory.compare(data, options(discover=tmp_path))[0] == []
    repository(tmp_path / "group" / "surprise", {"a": "1"})
    repository(tmp_path / "_artifacts" / "copy", {"a": "1"})
    bad, _ = inventory.compare(data, options(discover=tmp_path))
    assert len(bad) == 1 and "surprise is missing from the inventory" in bad[0]


def test_a_work_tree_counts_as_its_main_repository(data, tmp_path):
    repository(tmp_path / "agentops", {"a": "1"})
    subprocess.run(["git", "-C", str(tmp_path / "agentops"), "worktree", "add", "-q",
                    str(tmp_path / "odd-name")], check=True, capture_output=True)
    assert inventory.compare(data, options(discover=tmp_path))[0] == []


def test_the_forge_list_finds_missing_and_misfiled_repositories(data, tmp_path):
    listing = tmp_path / "forge.json"
    listing.write_text(json.dumps([{"name": "agentops", "visibility": "PRIVATE"},
                                   {"name": "surprise", "visibility": "PUBLIC"},
                                   {"name": "vuoro", "visibility": "PUBLIC"}]))
    bad, _ = inventory.compare(data, options(forge_list=listing))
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


HIDDEN = {"name": "hidden-thing", "visibility": "private", "forge": "github"}
NAMED = {"name": "vuoro-cloud", "visibility": "private", "forge": "github", "aliases": ["cloud-alias"],
         "forge_name": "cloud-forge-name",
         "published_in": "docs/plans/agentops/2026-10-18-estate-contract-rewrite.md"}


@pytest.mark.parametrize("text", [
    "hidden-thing", "bayleafwalker/hidden-thing", "https://github.com/bayleafwalker/hidden-thing",
    "Hidden-Thing", "hidden-thing/src/a.py", "(hidden-thing)",
    "vuoro-cloud:src/a.py", "bayleafwalker/vuoro-cloud/src/a.py", "Vuoro-Cloud/src", "called by vuoro-cloud",
    "cloud-alias", "cloud-forge-name", "bayleafwalker/Cloud-Forge-Name",
])
@pytest.mark.parametrize("place", ["rationale", "statement", "gaps", "repository"])
def test_no_form_of_a_private_name_is_published(data, text, place):
    whole = complete_with(data, HIDDEN, NAMED)
    if place == "rationale":
        whole["boundaries"][0]["rationale"] = f"See {text}."
    elif place == "statement":
        whole["statement"] += f" See {text}."
    elif place == "gaps":
        whole["gaps"].append(f"See {text}.")
    else:
        whole["repositories"][0]["no_interface_reason"] = f"See {text}."
    public = inventory.publish(whole, forge_of(data))
    assert any("private repository" in line for line in inventory.guard(public, whole, forge_of(data)))


def test_an_already_public_owner_name_may_stay_an_owner(data):
    whole = complete_with(data, NAMED)
    whole["boundaries"][0]["owner"] = "vuoro-cloud"
    whole["boundaries"][0]["implementation_item"] = "vuoro-cloud#2741"
    assert inventory.guard(inventory.publish(whole, forge_of(data)), whole, forge_of(data)) == []


def test_published_in_must_name_the_repository(data):
    whole = complete_with(data, {**NAMED, "published_in": "README.md", "name": "litany"})
    assert any("published_in does not name it" in line for line in inventory.check(whole, complete=True))


def test_one_forge_identity_cannot_have_two_rows(data):
    impostor = {"name": "cred-broker", "visibility": "public", "forge": "github"}
    whole = complete_with(data, impostor)
    assert any("same forge repository" in line for line in inventory.check(whole, complete=True))
    assert any("same forge repository" in line for line in inventory.check(whole))


@pytest.mark.parametrize("text", ["on the devbox", "installed everywhere", "in the live catalog", "still running"])
@pytest.mark.parametrize("place", [
    lambda d, t: d.update(statement=t), lambda d, t: d["gaps"].append(t), lambda d, t: d.update(migration_rule=t),
    lambda d, t: d["repositories"][0].update(no_interface_reason=t),
    lambda d, t: d["boundaries"][0].update(contract=t),
    lambda d, t: d["boundaries"][0]["source"]["evidence"][0].update(path=t),
])
def test_live_wording_is_refused_everywhere(data, place, text):
    place(data, text)
    assert refused(data, "describes what runs")


@pytest.mark.parametrize("place", [
    lambda d: d, lambda d: d["repositories"][0], lambda d: d["withheld"], lambda d: d["boundaries"][0],
    lambda d: d["boundaries"][0]["source"], lambda d: d["boundaries"][0]["source"]["evidence"][0],
    lambda d: d["boundaries"][0]["consumers"], lambda d: d["boundaries"][0]["consumers"]["known"][0],
    lambda d: next(b for b in d["boundaries"] if b.get("members"))["members"][0],
    lambda d: d["boundaries"][0]["cutover"],
    lambda d: next(b for b in d["boundaries"] if "retirement_candidate" in b)["retirement_candidate"],
])
def test_an_unlisted_key_is_refused(data, place):
    place(data)["remark"] = "anything"
    assert refused(data, "unlisted key remark")


@pytest.mark.parametrize("name", ["vuoro-cloud", "appservice", "gitops-nixos"])
def test_known_private_names_are_refused_offline(data, name):
    data["boundaries"][0]["rationale"] = f"Called by {name}."
    assert refused(data, "private repository")


def test_confirm_refuses_a_listed_repository_github_does_not_show(data, monkeypatch, capsys):
    monkeypatch.setattr(inventory, "forge_public", lambda: forge_of(data) - {"flowlab"})
    assert inventory.main(["--confirm"]) == 1
    assert "flowlab: the forge does not confirm it is public" in capsys.readouterr().err


def test_every_listed_repository_is_public_on_github_now(data):
    try:
        forge = inventory.forge_public()
    except OSError as exc:
        pytest.skip(f"GitHub not reachable: {exc}")
    assert forge_of(data) <= forge


@pytest.mark.parametrize("field", ["item", "captured_at"])
@pytest.mark.parametrize("text", ["hidden-thing", "vuoro-cloud:src/a.py"])
def test_the_short_fields_are_searched_too(data, field, text):
    whole = complete_with(data, HIDDEN, NAMED)
    whole[field] = text
    public = inventory.publish(whole, forge_of(data))
    assert any("private repository" in line for line in inventory.guard(public, whole, forge_of(data)))


@pytest.mark.parametrize("place", [
    lambda d: d["repositories"][0], lambda d: d["boundaries"][0],
    lambda d: next(b for b in d["boundaries"] if b.get("members"))["members"][0],
])
def test_an_owner_is_a_name_and_not_a_sentence(data, place):
    place(data)["owner"] = "vuoro-cloud, which signs people in with a password"
    assert refused(data, "owner must be a bare name")
