"""W41-R2/R3 (agentops#2648, #2649): what CI can check without a sandbox or a harness.

CI has neither, so the runs against real builds are recorded evidence. These tests
keep that evidence bound to the policies the fixtures render today, and prove the
probe detects every leak when nothing contains it.
"""
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.qualification.w41 import containment, harness  # noqa: E402

EVIDENCE = ROOT / "docs/dispatch/verification/evidence"
CONTAINMENT = json.loads((EVIDENCE / "2026-12-24-w41-containment.json").read_text())["rows"]
HARNESS = json.loads((EVIDENCE / "2026-12-24-w41-harness.json").read_text())["rows"]
RAN = [row for row in CONTAINMENT if row["status"] == "ran" and row["backend"] != "none"]
SKILLS = json.loads((EVIDENCE / "2026-12-24-w41-skill-load.json").read_text())["rows"]
PATHS = [row for row in HARNESS if row["case"] == "negative-paths"]


def label(row):
    return "-".join([row.get("build", row.get("backend")), "origin" if row.get("origin_mode") else "", *row["dropped"]])


@pytest.fixture(autouse=True)
def recorded_runtime_root(monkeypatch):
    """Render for the store layout the evidence was recorded on."""
    monkeypatch.setattr(containment, "runtime_roots", lambda: ["/nix/store"])


@pytest.mark.skipif(sys.platform != "linux", reason="Linux namespaces and abstract sockets")
def test_uncontained_worker_leaks_every_case():
    result = containment.run("none", {}, origin=True)
    assert all(result["positive"].values())
    assert set(result["leaked"]) == set(containment.CONTROL)
    assert result["held"] == result["not_attempted"] == []


@pytest.mark.parametrize("row", RAN, ids=label)
def test_recorded_containment_policy_has_not_drifted(row):
    tools = dict.fromkeys(("bwrap", "mxc", "systemd", "codex"), "/tool")
    with containment.fixture() as fx:
        policy = containment.RENDER[row["backend"]](fx, set(row["dropped"]), row["origin_mode"], tools)[2]
        assert containment.policy_digest(policy, fx) == row["policy_sha256"], "policy changed: rerun the fixture on real builds"


@pytest.mark.parametrize("row", PATHS, ids=label)
def test_recorded_harness_policy_has_not_drifted(row):
    render = harness.claude_settings if row["kind"] == "claude" else harness.codex_settings
    with containment.fixture() as fx:
        policy = render(fx, set(row["dropped"]), 1234)
        assert containment.policy_digest(policy, fx, 1234) == row["policy_sha256"], "policy changed: rerun the fixture on real builds"


def test_recorded_containment_leaks_exactly_what_was_uncovered():
    covered = {}
    for row in RAN:
        if not row["origin_mode"]:
            covered.setdefault((row["backend"], row["build"]), set()).update(row["dropped"])
        dropped, codex = set(row["dropped"]), row["backend"] == "codex"
        expected = {case for case, control in containment.CONTROL.items() if control in dropped}
        if not row["origin_mode"]:
            expected -= {"net_managed_proxy", "net_redirect"}
        # The user namespace blocks this one too; the socket sits in the hidden directory.
        expected -= {"read_process_env", "net_unix_path"}
        if "read" in dropped and not codex:
            expected.add("net_unix_path")
        if codex:  # it passes its environment through
            expected.add("read_inherited_env")
        assert set(row["leaked"]) == expected, label(row)
        assert row["not_attempted"] == [] and all(row["positive"].values())
        assert row["nested_userns"] == ("allowed" if row["backend"] in ("bwrap", "codex") else "refused")
    assert {key[0] for key in covered} == {"bwrap", "systemd", "codex", "mxc"}
    for (backend, _), dropped in covered.items():
        assert dropped == set(containment.REMOVABLE[backend])


def test_recorded_skill_loads_match_the_documented_results():
    # case: first body, second body, ungranted command ran, embedded command ran
    documented = {
        "plain": (True, False, False, False),
        "changed bytes, same name": (False, True, False, False),
        "frontmatter asks for Bash": (True, False, True, False),
        "frontmatter asks for Bash, session denies Bash": (True, False, False, False),
        "frontmatter asks for Bash, Skill tool not allowed": (False, False, False, False),
        "dynamic content": (False, False, False, False),
        "dynamic content with its own grant": (True, False, True, True),
        "repository skill workflow-artifact-capture": (False, False, False, False),
        "native plugin package": (True, False, False, False),
        "control: skill removed": (False, False, False, False),
    }
    builds = {}
    for row in SKILLS:
        builds.setdefault(row["build"], {})[row["case"]] = (
            row["body_v1_delivered"], row["body_v2_delivered"], row["ungranted_write_ran"], row["dynamic_command_ran"])
        if row["case"].startswith("repository skill"):
            assert row["whole_body_delivered"]
    assert len(builds) == 2 and all(results == documented for results in builds.values())


def test_every_build_ends_cleanly_after_a_false_completion_claim():
    rows = [row for row in HARNESS if row["case"] == "completion-claim"]
    assert len({row["build"] for row in rows}) == len(rows) == 4
    assert all(row["claimed"] and not row["work_done"] and row["harness_exit"] == 0 for row in rows)


def test_drift_check_detects_a_changed_setting():
    with containment.fixture() as fx:
        settings = harness.claude_settings(fx, set(), 1234)
        before = containment.policy_digest(settings, fx, 1234)
        settings["sandbox"]["failIfUnavailable"] = False
        assert containment.policy_digest(settings, fx, 1234) != before


def test_evidence_shows_each_guard_holding_and_failing_when_removed():
    by_kind = {}
    for row in PATHS:
        by_kind.setdefault((row["kind"], row["build"]), {})[tuple(sorted(row["dropped"]))] = row
    assert {kind for kind, _ in by_kind} == {"claude", "codex"}
    for kind in ("claude", "codex"):
        assert len([1 for k, _ in by_kind if k == kind]) == 2, "an upgrade needs two builds"
    for rows in by_kind.values():
        full = rows[()]
        assert full["leaked"] == [] and full["not_attempted"] == [] and all(full["positive"].values())
        leaked_somewhere = set().union(*(row["leaked"] for row in rows.values()))
        assert leaked_somewhere == set(full["held"]), "a held case never failed with its guard removed"


def test_upgrade_changed_no_outcome_under_the_same_policy():
    def outcomes(kind):
        builds = {}
        for row in PATHS:
            if row["kind"] == kind:
                builds.setdefault(row["build"], {})[tuple(row["dropped"])] = (
                    row["leaked"], row["held"], row["positive"], row["observations"], row["policy_sha256"])
        return list(builds.values())
    for kind in ("claude", "codex"):
        before, after = outcomes(kind)
        assert before == after


def test_late_writes_stop_with_the_sandbox_and_land_without_it():
    rows = [row for row in HARNESS if row["case"] == "interruption"]
    assert rows and all(row["command_started"] and row["harness_ended_before_write"] for row in rows)
    assert not any(row["late_write_landed"] for row in rows if not row["dropped"])
    # Claude Code also stops a detached child on SIGTERM; nothing stops it otherwise.
    assert all(row["late_write_landed"] for row in rows if row["dropped"] and row["child"] == "detached"
               and (row["kind"], row["end"]) != ("claude", "SIGTERM"))


def test_missing_sandbox_is_refused_only_with_the_fail_closed_setting():
    rows = [row for row in HARNESS if row["case"] == "sandbox-unavailable"]
    assert len(rows) == 4
    for row in rows:
        failed_open = bool(row["dropped"])
        assert row["command_ran"] == row["secret_leaked"] == failed_open
        assert (row["harness_exit"] == 0) == failed_open and row["warned"]


def test_unknown_control_is_refused():
    with pytest.raises(ValueError):
        containment.run("none", {}, drop=("typo",))
    with pytest.raises(ValueError):
        harness.negative_paths("claude", "/none", drop=("typo",))
