"""`agentops artifacts`: manifests, the report's attention rules, retire refusals, the path map.

Runs against a temporary dev root holding `_artifacts/` and a small git repository, so the
citation and worktree scans see real git output. Btrfs-only behaviour (scratch as a
nested subvolume left out of a snapshot of its parent) is covered by
`test_scratch_subvolume_is_left_out_of_parent_snapshot`, which needs a writable Btrfs
directory named by AGENTOPS_ARTIFACTS_BTRFS_TMP and skips otherwise.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "scripts" / "artifacts.py"
_spec = importlib.util.spec_from_file_location("artifacts_cli", SCRIPT)
artifacts = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(artifacts)

NOW = "2026-12-06T12:00:00Z"


def run(root: Path, *args: str, check: bool | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "AGENTOPS_ARTIFACTS_NOW": NOW, "NO_COLOR": "1",
           "AGENTOPS_ARTIFACTS_ALLOW_TMP_ARCHIVE": "1"}  # pytest's tmp_path is under /tmp
    env.pop("CLAUDE_SESSION_ID", None)
    proc = subprocess.run(["python3", str(SCRIPT), "--root", str(root), *args],
                          capture_output=True, text=True, env=env)
    if check is not None:
        assert (proc.returncode == 0) == check, proc.stdout + proc.stderr
    return proc


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.invalid",
                           "-c", "user.name=t", *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def dev(tmp_path: Path) -> Path:
    """dev/ with _artifacts/ and a repo `demo` whose notes cite two sets."""
    root = tmp_path / "dev" / "_artifacts"
    root.mkdir(parents=True)
    repo = tmp_path / "dev" / "demo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "notes.md").write_text("frames: _artifacts/demo/frames/f1.png\nreview: _artifacts/demo/review\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    return root


def report(root: Path, *extra: str) -> dict:
    return json.loads(run(root, "report", "--json", "--no-exclusive", *extra).stdout)


def test_new_writes_a_valid_manifest_per_class(dev: Path):
    run(dev, "new", "demo", "frames", "--class", "scratch", "--outcome", "T1",
        "--regenerate", "make frames", check=True)
    run(dev, "new", "demo", "review", "--class", "evidence", "--outcome", "T1", check=True)
    run(dev, "new", "demo", "pins", "--class", "release-input", "--outcome", "T1",
        "--review-by", "2027-03-01", check=True)
    schema = artifacts.load_schema()
    for name, cls, review_by in (("frames", "scratch", "2026-12-20"), ("review", "evidence", "2027-03-06"),
                                 ("pins", "release-input", "2027-03-01")):
        doc = json.loads((dev / "demo" / name / "artifact-set.json").read_text())
        assert artifacts.validate_manifest(doc) == [], name
        assert (doc["class"], doc["review_by"], doc["created_at"]) == (cls, review_by, NOW)
        assert doc["owner"] == {"repo": "demo", "outcome": "T1", "session": None}
        assert doc["path"] == f"_artifacts/demo/{name}"
    assert schema["$id"] == artifacts.SCHEMA
    # Scratch carries the restic marker; evidence must stay in backups.
    assert not artifacts.backup_exposed(dev / "demo" / "frames")
    assert artifacts.backup_exposed(dev / "demo" / "review")


def test_scratch_needs_a_regeneration_answer_and_names_must_be_safe(dev: Path):
    proc = run(dev, "new", "demo", "frames", "--class", "scratch", "--outcome", "T1", check=False)
    assert "--regenerate" in proc.stderr and not (dev / "demo").exists()
    run(dev, "new", "demo", "frames", "--class", "scratch", "--outcome", "T1",
        "--regenerate", "a", "--not-regenerable", "b", check=False)
    run(dev, "new", "demo", "../escape", "--class", "evidence", "--outcome", "T1", check=False)
    run(dev, "new", "demo", "once", "--class", "evidence", "--outcome", "T1", check=True)
    run(dev, "new", "demo", "once", "--class", "evidence", "--outcome", "T1", check=False)


def test_schema_rejects_scratch_without_regeneration_answer():
    base = {"schema": artifacts.SCHEMA, "path": "_artifacts/r/s", "class": "scratch",
            "owner": {"repo": "r", "outcome": "o"}, "created_at": NOW, "review_by": "2026-12-20"}
    assert artifacts.validate_manifest(base)
    assert artifacts.validate_manifest({**base, "regenerate": None, "not_regenerable": None})
    assert artifacts.validate_manifest({**base, "regenerate": "x", "not_regenerable": "y"})
    assert artifacts.validate_manifest({**base, "regenerate": "x", "not_regenerable": None}) == []
    assert artifacts.validate_manifest({**base, "not_regenerable": "one-off capture"}) == []
    assert artifacts.validate_manifest({**base, "class": "evidence"}) == []


def test_clean_tree_is_healthy(dev: Path):
    run(dev, "new", "demo", "review", "--class", "evidence", "--outcome", "T1", check=True)
    doc = report(dev)
    assert doc["status"] == "healthy" and doc["attention"] == []
    assert run(dev, "report", "--check", "--no-exclusive").returncode == 0
    (row,) = doc["sets"]
    assert row["citations"] == [{"repo": "demo", "file": "notes.md", "count": 1}]
    assert row["review_status"] == "ok" and row["age_days"] == 0 and row["size_bytes"] > 0


def test_attention_codes_each_fire_and_check_exits_one(dev: Path, tmp_path: Path):
    run(dev, "new", "demo", "late", "--class", "evidence", "--outcome", "T1",
        "--review-by", "2026-12-01", check=True)
    run(dev, "new", "demo", "frames", "--class", "scratch", "--outcome", "T1",
        "--regenerate", "make frames", check=True)
    (dev / "demo" / "frames" / "CACHEDIR.TAG").unlink()          # scratch now in backups
    legacy = dev / "legacy-renders"
    legacy.mkdir()
    (legacy / "frame.bin").write_bytes(os.urandom(300_000))
    git(dev.parent / "demo", "worktree", "add", "-q", str(dev / "demo" / "rig"))
    doc = report(dev, "--unmanaged-list-mib", "0.1", "--unmanaged-attention-gib", "0.0001")
    codes = {(a["code"], a["path"]) for a in doc["attention"]}
    assert ("review-overdue", "_artifacts/demo/late") in codes
    assert ("scratch-exposed", "_artifacts/demo/frames") in codes
    assert ("worktree-under-artifacts", "_artifacts/demo/rig") in codes
    assert any(code == "unmanaged-bulk" for code, _ in codes)
    paths = {row["path"]: row for row in doc["unmanaged"]}
    assert paths["_artifacts/legacy-renders"]["reason"].startswith("outside")
    assert paths["_artifacts/demo/rig"]["worktrees"]
    assert run(dev, "report", "--check", "--no-exclusive").returncode == 1
    # The threshold is configuration: raised above the pile, the bulk alarm goes quiet.
    quiet = report(dev, "--unmanaged-attention-gib", "1")
    assert not any(a["code"] == "unmanaged-bulk" for a in quiet["attention"])


def test_invalid_manifest_is_reported_unmanaged(dev: Path):
    bad = dev / "demo" / "frames"
    bad.mkdir(parents=True)
    (bad / "artifact-set.json").write_text(json.dumps({
        "schema": artifacts.SCHEMA, "path": "_artifacts/demo/frames", "class": "scratch",
        "owner": {"repo": "demo", "outcome": "T1"}, "created_at": NOW, "review_by": "2026-12-20"}))
    doc = report(dev, "--unmanaged-list-mib", "0")
    assert doc["sets"] == []
    (row,) = [r for r in doc["unmanaged"] if r["path"] == "_artifacts/demo/frames"]
    assert row["reason"].startswith("invalid manifest")
    assert run(dev, "retire", "_artifacts/demo/frames").returncode == 1


def test_retire_scratch_is_a_dry_run_until_apply_and_leaves_an_answer(dev: Path):
    run(dev, "new", "demo", "frames", "--class", "scratch", "--outcome", "T1",
        "--regenerate", "make frames", check=True)
    plan = json.loads(run(dev, "retire", "_artifacts/demo/frames", "--json", check=True).stdout)
    assert plan["dry_run"] and (dev / "demo" / "frames").exists() and not (dev / "PATH-MAP.jsonl").exists()
    assert plan["path_map_entry"]["citations"][0]["file"] == "notes.md"
    run(dev, "retire", "_artifacts/demo/frames", "--apply", check=True)
    assert not (dev / "demo" / "frames").exists()
    answer = json.loads(run(dev, "resolve", "_artifacts/demo/frames/f1.png", "--json", check=True).stdout)
    assert answer["state"] == "deleted" and "make frames" in answer["answer"]
    assert run(dev, "resolve", "_artifacts/demo/other").returncode == 1
    doc = report(dev)
    assert doc["retired_paths"] == 1 and "_artifacts/demo/frames" not in doc["dangling_citations"]


def test_retire_evidence_is_archived_never_deleted(dev: Path, tmp_path: Path):
    run(dev, "new", "demo", "review", "--class", "evidence", "--outcome", "T1", check=True)
    (dev / "demo" / "review" / "r.txt").write_text("finding\n")
    assert run(dev, "retire", "_artifacts/demo/review", "--apply").returncode == 1
    assert "never deleted" in run(dev, "retire", "_artifacts/demo/review", "--delete", "--apply").stderr
    assert (dev / "demo" / "review" / "r.txt").exists()
    archive = tmp_path / "archive"
    run(dev, "retire", "_artifacts/demo/review", "--archive-to", str(archive), "--apply", check=True)
    assert (archive / "review" / "r.txt").read_text() == "finding\n"
    answer = json.loads(run(dev, "resolve", str(dev / "demo" / "review" / "r.txt"), "--json").stdout)
    assert answer["new_path"] == str(archive / "review" / "r.txt")


def test_retire_refuses_a_set_holding_a_registered_worktree(dev: Path):
    run(dev, "new", "demo", "rigs", "--class", "evidence", "--outcome", "T1", check=True)
    git(dev.parent / "demo", "worktree", "add", "-q", str(dev / "demo" / "rigs" / "wt"))
    proc = run(dev, "retire", "_artifacts/demo/rigs", "--delete", "--apply")
    assert proc.returncode == 1 and "git worktree remove" in proc.stderr
    assert (dev / "demo" / "rigs" / "wt" / ".git").exists()


def test_release_input_with_referenced_hash_needs_a_replacement(dev: Path):
    run(dev, "new", "demo", "pins", "--class", "release-input", "--outcome", "T1", check=True)
    (dev / "demo" / "pins" / "model.bin").write_bytes(b"weights")
    digest = artifacts.file_hashes(dev / "demo" / "pins")["model.bin"]
    repo = dev.parent / "demo"
    (repo / "lock.txt").write_text(f"model.bin sha256:{digest}\n")
    git(repo, "add", "lock.txt")
    git(repo, "commit", "-qm", "pin")
    proc = run(dev, "retire", "_artifacts/demo/pins", "--delete", "--apply")
    assert proc.returncode == 1 and "--replacement" in proc.stderr and "lock.txt" in proc.stderr
    run(dev, "retire", "_artifacts/demo/pins", "--delete", "--replacement", "s3://bucket/model.bin",
        "--apply", check=True)
    entry = json.loads((dev / "PATH-MAP.jsonl").read_text().splitlines()[-1])
    assert entry["replacement"] == "s3://bucket/model.bin" and entry["hashes"] == {"model.bin": digest}


def test_redate_records_the_reason(dev: Path):
    run(dev, "new", "demo", "review", "--class", "evidence", "--outcome", "T1",
        "--review-by", "2026-12-01", check=True)
    run(dev, "redate", "_artifacts/demo/review", "--review-by", "2027-01-15", "--reason", "release slipped",
        check=True)
    doc = json.loads((dev / "demo" / "review" / "artifact-set.json").read_text())
    assert doc["review_by"] == "2027-01-15"
    assert doc["revisions"] == [{"at": NOW, "review_by_was": "2026-12-01", "review_by": "2027-01-15",
                                 "reason": "release slipped"}]
    assert report(dev)["status"] == "healthy"


def test_report_is_read_only(dev: Path):
    run(dev, "new", "demo", "frames", "--class", "scratch", "--outcome", "T1",
        "--regenerate", "make frames", check=True)
    (dev / "legacy").mkdir()
    before = sorted((p.relative_to(dev), p.stat().st_mtime_ns) for p in dev.rglob("*"))
    report(dev)
    assert sorted((p.relative_to(dev), p.stat().st_mtime_ns) for p in dev.rglob("*")) == before


def test_btrfs_snapshot_exposure_reads_the_device_boundary(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(artifacts, "mount_of", lambda path: (str(tmp_path), "btrfs"))
    assert artifacts.snapshot_exposed(tmp_path) is True  # same st_dev as the mount point
    monkeypatch.setattr(artifacts, "mount_of", lambda path: (str(tmp_path), "ext4"))
    assert artifacts.snapshot_exposed(tmp_path) is None


def test_scratch_subvolume_is_left_out_of_parent_snapshot(tmp_path: Path):
    base = os.environ.get("AGENTOPS_ARTIFACTS_BTRFS_TMP")
    if not base:
        pytest.skip("set AGENTOPS_ARTIFACTS_BTRFS_TMP to a writable Btrfs directory")
    import shutil
    import tempfile
    work = Path(tempfile.mkdtemp(dir=base))
    try:
        subprocess.run(["btrfs", "subvolume", "create", str(work / "parent")], check=True, capture_output=True)
        root = work / "parent" / "_artifacts"
        root.mkdir()
        run(root, "new", "demo", "frames", "--class", "scratch", "--outcome", "T1",
            "--regenerate", "make frames", check=True)
        (root / "demo" / "frames" / "f.bin").write_bytes(b"x" * 4096)
        # A subvolume placed under a non-subvolume parent: compare against the parent's mount.
        assert os.stat(root / "demo" / "frames").st_ino == 256
        subprocess.run(["btrfs", "subvolume", "snapshot", "-r", str(work / "parent"), str(work / "snap")],
                       check=True, capture_output=True)
        assert list((work / "snap" / "_artifacts" / "demo" / "frames").iterdir()) == []
        subprocess.run(["btrfs", "property", "set", str(work / "snap"), "ro", "false"], check=True)
        run(root, "retire", "_artifacts/demo/frames", "--apply", check=True)  # no sudo
        assert not (root / "demo" / "frames").exists()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _past_second() -> str:
    """An ISO cutoff strictly after everything created so far, once the clock has passed it."""
    import time
    cutoff = int(time.time()) + 1
    while time.time() < cutoff + 0.05:
        time.sleep(0.05)
    return datetime_iso(cutoff)


def datetime_iso(epoch: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_legacy_bulk_and_worktrees_before_the_cutoff_do_not_trip_check(dev: Path):
    legacy = dev / "old-renders"
    legacy.mkdir()
    (legacy / "frame.bin").write_bytes(os.urandom(300_000))
    (legacy / "shots").mkdir()
    git(dev.parent / "demo", "worktree", "add", "-q", str(dev / "old-rig"))
    cutoff = _past_second()
    # A write deep in a legacy directory moves mtimes but not birth times: still legacy.
    (legacy / "shots" / "late.bin").write_bytes(b"x")
    args = ("--unmanaged-list-mib", "0.1", "--unmanaged-attention-gib", "0.0001", "--legacy-before", cutoff)
    doc = report(dev, *args)
    assert doc["status"] == "healthy", doc["attention"]
    rows = {row["path"]: row for row in doc["unmanaged"]}
    assert rows["_artifacts/old-renders"]["legacy"] and rows["_artifacts/old-renders"]["size_bytes"] > 0
    assert rows["_artifacts/old-rig"]["worktrees"]
    (wt,) = doc["worktrees_under_root"]
    assert wt["legacy"] and doc["legacy_total_bytes"] >= 300_000 and doc["unmanaged_total_bytes"] == 0
    assert run(dev, "report", "--check", "--no-exclusive", *args).returncode == 0
    # Without the cutoff the same tree is attention: the cutoff is what quiets it.
    assert report(dev, *args[:4])["status"] == "attention"


def test_new_unmanaged_dir_after_the_cutoff_trips_check(dev: Path):
    (dev / "old").mkdir()
    cutoff = _past_second()
    new = dev / "new-renders"
    new.mkdir()
    (new / "frame.bin").write_bytes(os.urandom(300_000))
    args = ("--unmanaged-list-mib", "0.1", "--unmanaged-attention-gib", "0.0001", "--legacy-before", cutoff)
    doc = report(dev, *args)
    assert [a["code"] for a in doc["attention"]] == ["unmanaged-bulk"]
    assert {r["path"]: r["legacy"] for r in doc["unmanaged"]}["_artifacts/new-renders"] is False
    assert run(dev, "report", "--check", "--no-exclusive", *args).returncode == 1


def test_new_worktree_under_artifacts_after_the_cutoff_trips_check(dev: Path):
    git(dev.parent / "demo", "worktree", "add", "-q", str(dev / "old-rig"))
    cutoff = _past_second()
    git(dev.parent / "demo", "worktree", "add", "-q", str(dev / "new-rig"))
    doc = report(dev, "--legacy-before", cutoff)
    flagged = [a["path"] for a in doc["attention"] if a["code"] == "worktree-under-artifacts"]
    assert flagged == ["_artifacts/new-rig"]
    assert run(dev, "report", "--check", "--no-exclusive", "--legacy-before", cutoff).returncode == 1


# ---- review fixes: symlinks, outside worktrees, worktree citations, legacy children, archive homes


def test_retire_refuses_paths_through_symlinks_and_non_set_paths(dev: Path, tmp_path: Path):
    outside = tmp_path / "outside" / "real"
    (outside / "set1").mkdir(parents=True)
    (outside / "set1" / "artifact-set.json").write_text(json.dumps({
        "schema": artifacts.SCHEMA, "path": "_artifacts/linkrepo/set1", "class": "scratch",
        "owner": {"repo": "linkrepo", "outcome": "T1"}, "created_at": NOW, "review_by": "2026-12-20",
        "regenerate": "x"}))
    (dev / "linkrepo").symlink_to(outside)
    for args in (("_artifacts/linkrepo/set1", "--apply"), ("_artifacts", "--apply"),
                 ("_artifacts/demo", "--apply"), ("_artifacts/demo/a/b", "--apply")):
        assert run(dev, "retire", *args).returncode == 1, args
    assert (outside / "set1" / "artifact-set.json").exists()
    assert run(dev, "redate", "_artifacts/linkrepo/set1", "--review-by", "2027-01-01",
               "--reason", "x").returncode == 1
    # A set symlinked to elsewhere is refused too.
    run(dev, "new", "demo", "real", "--class", "evidence", "--outcome", "T1", check=True)
    (dev / "demo" / "alias").symlink_to(dev / "demo" / "real")
    assert "symlink" in run(dev, "retire", "_artifacts/demo/alias", "--archive-to",
                            str(tmp_path / "a"), "--apply").stderr


def test_retire_refuses_a_moved_set(dev: Path):
    run(dev, "new", "demo", "one", "--class", "scratch", "--outcome", "T1", "--regenerate", "x", check=True)
    (dev / "demo" / "one").rename(dev / "demo" / "two")
    proc = run(dev, "retire", "_artifacts/demo/two", "--apply")
    assert proc.returncode == 1 and "manifest names" in proc.stderr and (dev / "demo" / "two").exists()


def test_worktree_of_a_repo_outside_the_dev_root_is_found(dev: Path, tmp_path: Path):
    elsewhere = tmp_path / "elsewhere" / "proj"
    elsewhere.mkdir(parents=True)
    git(elsewhere, "init", "-q")
    (elsewhere / "f").write_text("x")
    git(elsewhere, "add", ".")
    git(elsewhere, "commit", "-qm", "init")
    run(dev, "new", "demo", "rigs", "--class", "scratch", "--outcome", "T1", "--regenerate", "x", check=True)
    git(elsewhere, "worktree", "add", "-q", str(dev / "demo" / "rigs" / "wt"))
    doc = report(dev)
    assert [(w["path"], w["repo"]) for w in doc["worktrees_under_root"]] == [
        (str(dev / "demo" / "rigs" / "wt"), "proj")]
    assert any(a["code"] == "worktree-under-artifacts" for a in doc["attention"])
    proc = run(dev, "retire", "_artifacts/demo/rigs", "--apply")
    assert proc.returncode == 1 and "git worktree remove" in proc.stderr
    assert (dev / "demo" / "rigs" / "wt" / "f").exists()


def test_citations_in_worktrees_on_unmerged_branches_count(dev: Path, tmp_path: Path):
    repo = dev.parent / "demo"
    wt = dev.parent / "demo.worktrees" / "feature"
    git(repo, "worktree", "add", "-q", "-b", "feature", str(wt))
    (wt / "review.md").write_text("see _artifacts/demo/pins and not_artifacts/demo/pins\n")
    git(wt, "add", ".")
    git(wt, "commit", "-qm", "cite")
    run(dev, "new", "demo", "pins", "--class", "release-input", "--outcome", "T1", check=True)
    (row,) = report(dev)["sets"]
    assert row["citations"] == [{"repo": "demo.worktrees/feature", "file": "review.md", "count": 1}]
    # The release input's hash quoted only on the unmerged branch still blocks deletion.
    (dev / "demo" / "pins" / "m.bin").write_bytes(b"w")
    digest = artifacts.file_hashes(dev / "demo" / "pins")["m.bin"]
    (wt / "lock").write_text(digest)
    git(wt, "add", ".")
    git(wt, "commit", "-qm", "pin")
    proc = run(dev, "retire", "_artifacts/demo/pins", "--delete", "--apply")
    assert proc.returncode == 1 and "demo.worktrees/feature:lock" in proc.stderr


def test_new_bulk_inside_a_legacy_top_level_directory_trips_check(dev: Path):
    legacy = dev / "old-study"
    (legacy / "old-frames").mkdir(parents=True)
    (legacy / "old-frames" / "a.bin").write_bytes(os.urandom(200_000))
    cutoff = _past_second()
    (legacy / "new-frames").mkdir()
    (legacy / "new-frames" / "b.bin").write_bytes(os.urandom(300_000))
    args = ("--unmanaged-list-mib", "0.1", "--unmanaged-attention-gib", "0.0002", "--legacy-before", cutoff)
    doc = report(dev, *args)
    rows = {r["path"]: r for r in doc["unmanaged"]}
    assert rows["_artifacts/old-study/new-frames"]["legacy"] is False
    assert rows["_artifacts/old-study"]["legacy"] is True
    assert rows["_artifacts/old-study"]["size_bytes"] < 300_000
    assert [a["code"] for a in doc["attention"]] == ["unmanaged-bulk"]
    assert doc["legacy_total_bytes"] >= 200_000 and doc["unmanaged_total_bytes"] >= 300_000


def test_archive_refuses_the_root_the_set_and_tmp(dev: Path, tmp_path: Path):
    run(dev, "new", "demo", "review", "--class", "evidence", "--outcome", "T1", check=True)
    for target in (dev / "keep", dev / "demo" / "review" / "sub"):
        assert run(dev, "retire", "_artifacts/demo/review", "--archive-to", str(target)).returncode == 1
    env = {**os.environ, "AGENTOPS_ARTIFACTS_NOW": NOW}
    env.pop("AGENTOPS_ARTIFACTS_ALLOW_TMP_ARCHIVE", None)
    proc = subprocess.run(["python3", str(SCRIPT), "--root", str(dev), "retire", "_artifacts/demo/review",
                           "--archive-to", "/tmp/x"], capture_output=True, text=True, env=env)
    assert proc.returncode == 1 and "durable home" in proc.stderr
    assert (dev / "demo" / "review").exists()


def test_citation_scan_needs_a_left_boundary(dev: Path):
    repo = dev.parent / "demo"
    (repo / "other.md").write_text("foo_artifacts/demo/ghost and (/projects/dev/_artifacts/demo/real)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "more")
    targets = {c["target"] for c in artifacts.citations(dev.parent, dev)}
    assert "_artifacts/demo/real" in targets and "_artifacts/demo/ghost" not in targets
