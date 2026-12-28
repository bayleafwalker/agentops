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


# ------------------------------------------------------------- the durable store

@pytest.fixture
def store(dev: Path, tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("AGENTOPS_ARTIFACTS_STORE", str(tmp_path / "store"))
    return tmp_path / "store"


def evidence(dev: Path, name: str, *extra: str) -> Path:
    run(dev, "new", "demo", name, "--class", "evidence", "--outcome", "T1", *extra, check=True)
    return dev / "demo" / name


def test_durable_sets_are_created_in_the_store_and_scratch_is_not(dev: Path, store: Path):
    path = evidence(dev, "review")
    run(dev, "new", "demo", "frames", "--class", "scratch", "--outcome", "T1", "--regenerate", "x", check=True)
    assert path.is_symlink() and path.resolve() == store / "demo" / "review"
    assert not (dev / "demo" / "frames").is_symlink()
    assert not evidence(dev, "here", "--local").is_symlink()
    (path / "f.bin").write_bytes(os.urandom(300_000))
    doc = report(dev)
    rows = {r["path"]: r for r in doc["sets"]}
    assert rows["_artifacts/demo/review"]["stored"] and rows["_artifacts/demo/review"]["size_bytes"] > 290_000
    assert len(rows) == 3 and doc["unmanaged"] == [] and doc["status"] == "healthy"
    run(dev, "redate", "_artifacts/demo/review", "--review-by", "2027-04-01", "--reason", "r", check=True)
    assert path.is_symlink()


def test_the_default_store_never_applies_to_another_root(dev: Path, monkeypatch):
    monkeypatch.delenv("AGENTOPS_ARTIFACTS_STORE", raising=False)
    assert artifacts.store_home(dev) is None
    monkeypatch.setattr(artifacts.os.path, "ismount", lambda p: False)
    assert artifacts.store_home(Path(artifacts.DEFAULT_ROOT)) is None
    monkeypatch.setattr(artifacts.os.path, "ismount", lambda p: True)
    assert artifacts.store_home(Path(artifacts.DEFAULT_ROOT)) == Path(artifacts.DEFAULT_STORE)


def test_only_the_stores_own_link_counts_as_a_set(dev: Path, store: Path):
    evidence(dev, "review")
    (dev / "demo" / "alias").symlink_to(store / "demo" / "review")
    assert [r["path"] for r in report(dev)["sets"]] == ["_artifacts/demo/review"]
    run(dev, "retire", "_artifacts/demo/alias", "--archive-to", str(dev.parent), "--apply", check=False)
    assert (store / "demo" / "review" / "artifact-set.json").exists()


def test_relocate_moves_a_verified_copy_and_links_the_old_path(dev: Path, store: Path):
    path = evidence(dev, "review", "--local")
    (path / "sub").mkdir()
    (path / "sub" / "f.txt").write_text("content")
    (path / "sub" / "l").symlink_to("f.txt")
    (path / "sub").chmod(0o500)
    assert "dry run" in run(dev, "relocate", "_artifacts/demo/review", check=True).stdout
    assert not path.is_symlink() and not store.exists()
    run(dev, "relocate", "_artifacts/demo/review", "--apply", check=True)
    assert path.is_symlink() and (path / "sub" / "l").read_text() == "content"
    assert sorted(p.name for p in path.parent.iterdir()) == ["review"]
    assert "already in the store" in run(dev, "relocate", "_artifacts/demo/review", check=False).stderr


def test_relocate_leaves_the_original_when_the_copy_differs(dev: Path, store: Path, monkeypatch):
    path = evidence(dev, "review", "--local")
    (path / "f.txt").write_text("content")
    real = artifacts.listing
    monkeypatch.setattr(artifacts, "listing", lambda p: {} if store in p.parents else real(p))
    assert artifacts.main(["--root", str(dev), "relocate", "_artifacts/demo/review", "--apply"]) == 1
    assert not path.is_symlink() and (path / "f.txt").read_text() == "content"
    assert not (store / "demo" / "review").exists()


def test_relocate_refuses_scratch_and_worktrees(dev: Path, store: Path):
    run(dev, "new", "demo", "frames", "--class", "scratch", "--outcome", "T1", "--regenerate", "x", check=True)
    assert "scratch" in run(dev, "relocate", "_artifacts/demo/frames", "--apply", check=False).stderr
    path = evidence(dev, "review", "--local")
    git(dev.parent / "demo", "worktree", "add", "-q", str(path / "rig"))
    assert "worktree" in run(dev, "relocate", "_artifacts/demo/review", "--apply", check=False).stderr
    assert not path.is_symlink()


def test_a_worktree_in_a_stored_set_is_reported_once_and_blocks_retire(dev: Path, store: Path, tmp_path: Path):
    path = evidence(dev, "review")
    git(dev.parent / "demo", "worktree", "add", "-q", str(path / "rig"))
    codes = [(a["code"], a["path"]) for a in report(dev)["attention"]]
    assert codes == [("worktree-under-artifacts", "_artifacts/demo/review/rig")]
    run(dev, "retire", "_artifacts/demo/review", "--archive-to", str(tmp_path / "home"), "--apply", check=False)
    assert (path / "rig" / "notes.md").exists()


def test_retiring_a_stored_set_moves_its_content_and_removes_the_link(dev: Path, store: Path, tmp_path: Path):
    path = evidence(dev, "review")
    (path / "f.txt").write_text("content")
    run(dev, "retire", "_artifacts/demo/review", "--archive-to", str(tmp_path / "home"), "--apply", check=True)
    assert (tmp_path / "home" / "review" / "f.txt").read_text() == "content"
    assert not path.is_symlink() and not (store / "demo" / "review").exists()
    run(dev, "new", "demo", "pin", "--class", "release-input", "--outcome", "T1", check=True)
    run(dev, "retire", "_artifacts/demo/pin", "--delete", "--apply", check=True)
    assert not (dev / "demo" / "pin").is_symlink() and not (store / "demo" / "pin").exists()


def test_large_local_sets_and_caches_need_attention(dev: Path, store: Path):
    local, kept = evidence(dev, "local", "--local"), evidence(dev, "kept")
    limits = ("--local-attention-gib", "0.0002", "--cache-attention-gib", "0.0002")
    for path, sub in ((local, "data"), (kept, "trivy-cache/deep/node_modules")):
        (path / sub).mkdir(parents=True)
        (path / sub / "f.bin").write_bytes(os.urandom(300_000))
    doc = report(dev, *limits)
    assert {(a["code"], a["path"]) for a in doc["attention"]} == {
        ("large-local-set", "_artifacts/demo/local"), ("cache-in-durable-set", "_artifacts/demo/kept")}
    cached = next(r for r in doc["sets"] if r["path"].endswith("kept"))["cache_bytes"]
    assert 290_000 < cached < 500_000  # the nested match is not counted twice
    assert report(dev)["status"] == "healthy"


def test_git_markers_and_self_contained_fixtures_are_not_worktrees(dev: Path):
    path = evidence(dev, "review")
    (path / "sdists-v9").mkdir()
    (path / "sdists-v9" / ".git").touch()
    git(path, "init", "-q", "primary")
    git(path / "primary", "commit", "-q", "--allow-empty", "-m", "i")
    git(path / "primary", "worktree", "add", "-q", str(path / "linked"))
    assert report(dev)["worktrees_under_root"] == []


def test_release_input_cited_only_by_path_is_not_deleted(dev: Path, tmp_path: Path):
    run(dev, "new", "demo", "pins", "--class", "release-input", "--outcome", "T1", check=True)
    (dev / "demo" / "pins" / "data").write_text("x")
    repo = dev.parent / "demo"
    (repo / "release.md").write_text("release reads _artifacts/demo/pins/data\n")
    git(repo, "add", "release.md")
    git(repo, "commit", "-qm", "cite")
    proc = run(dev, "retire", "_artifacts/demo/pins", "--delete", "--apply")
    assert proc.returncode == 1 and "release.md" in proc.stderr
    assert (dev / "demo" / "pins" / "data").exists()
    run(dev, "retire", "_artifacts/demo/pins", "--delete", "--replacement", "s3://bucket/data", check=True)
    run(dev, "retire", "_artifacts/demo/pins", "--archive-to", str(tmp_path / "keep"), "--apply", check=True)
    assert (tmp_path / "keep" / "pins" / "data").read_text() == "x"


def test_a_missing_root_is_not_healthy(tmp_path: Path):
    root = tmp_path / "nope" / "_artifacts"
    assert run(root, "report", "--check", "--no-exclusive").returncode == 1
    assert [a["code"] for a in report(root)["attention"]] == ["root-missing"]


def test_a_root_that_is_a_link_is_measured(dev: Path, tmp_path: Path):
    moved = tmp_path / "other-disk"
    dev.rename(moved)
    dev.symlink_to(moved)
    (dev / "legacy").mkdir()
    (dev / "legacy" / "f").write_bytes(os.urandom(300_000))
    doc = report(dev, "--unmanaged-list-mib", "0.1", "--unmanaged-attention-gib", "0.0001")
    assert doc["unmanaged_total_bytes"] >= 300_000
    assert [a["code"] for a in doc["attention"]] == ["unmanaged-bulk"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
@pytest.mark.parametrize("mode", [0o000, 0o400])
@pytest.mark.parametrize("where", ["demo/x", "demo", "other"])
def test_an_unreadable_directory_is_reported_and_does_not_stop_the_report(dev: Path, where: str, mode: int):
    target = dev / where
    (target / "inner").mkdir(parents=True)
    target.chmod(mode)
    try:
        doc = report(dev)
        assert ("unreadable", f"_artifacts/{where}") in {(a["code"], a["path"]) for a in doc["attention"]}
    finally:
        target.chmod(0o755)


def test_a_file_name_that_is_not_utf8_does_not_stop_the_report(dev: Path):
    with open(os.fsencode(str(dev)) + b"/caf\xe9", "wb") as handle:
        handle.write(os.urandom(5000))
    proc = run(dev, "report", "--no-exclusive", "--unmanaged-list-mib", "0", check=True)
    assert "_artifacts/caf?" in proc.stdout
    assert report(dev, "--unmanaged-list-mib", "0")["unmanaged"]


def _cited_release_input(dev: Path, text: str) -> Path:
    run(dev, "new", "demo", "dot", "--class", "release-input", "--outcome", "T1", check=True)
    (dev / "demo" / "dot" / "data").write_text("x")
    repo = dev.parent / "demo"
    (repo / "release.md").write_text(text)
    git(repo, "add", "release.md")
    git(repo, "commit", "-qm", "cite")
    return repo


def test_a_citation_that_ends_a_sentence_still_counts(dev: Path):
    _cited_release_input(dev, "The release reads _artifacts/demo/dot.\n")
    proc = run(dev, "retire", "_artifacts/demo/dot", "--delete", "--apply")
    assert proc.returncode == 1 and "release.md" in proc.stderr
    assert (dev / "demo" / "dot" / "data").exists()


def test_a_failing_git_grep_does_not_allow_deletion(dev: Path, tmp_path: Path):
    repo = _cited_release_input(dev, "The release reads _artifacts/demo/dot/data\n")
    (repo / ".git" / "index").write_bytes(b"junk")
    proc = run(dev, "retire", "_artifacts/demo/dot", "--delete", "--apply")
    assert proc.returncode == 1 and "git grep failed in demo" in proc.stderr
    assert (dev / "demo" / "dot" / "data").exists()
    run(dev, "retire", "_artifacts/demo/dot", "--archive-to", str(tmp_path / "keep"), "--apply", check=True)
