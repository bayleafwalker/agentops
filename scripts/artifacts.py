#!/usr/bin/env python3
"""Artifact sets under _artifacts: declare, report, re-date, retire and resolve them.

Every bulk output an outcome writes goes in one artifact set,
`_artifacts/<repo>/<set>/`, with an `artifact-set.json` manifest naming its owner,
class, creation time and review-by date (schemas/artifact-set.v1.schema.json).

Classes:
  scratch        regenerable; deleted after the outcome closes. Created as a nested
                 Btrfs subvolume (outside /projects snapshots) holding a CACHEDIR.TAG
                 (outside restic backups run with --exclude-caches).
  evidence       cited; kept until its citations move into git or expire.
  release-input  a file whose hash a release or import verifies.

Evidence and release inputs live in the store, off the root's disk, and the set path is a
link to them; scratch stays in the root. The store is $AGENTOPS_ARTIFACTS_STORE, or
/media/project-artifact-archive/sets for the default root while /media is mounted.

Worktrees are not artifacts: rigs that need a checkout are registered worktrees
under <repo>.worktrees/, retired with `git worktree remove`. The report flags any
registered worktree under _artifacts, and retire refuses a set holding one.
`report --worktrees` lists which worktrees are finished, and `retire --worktrees LIST`
removes the ones on that list after a confirmation.

Commands:
  new      create a set with its manifest (prints the path)
  report   read-only: every set and unmanaged directory, with size, exposure,
           worktrees and git citations; --check exits 1 when attention is due;
           --legacy-before DATE lists older entries and worktrees as legacy;
           --worktrees reports the repositories' worktrees instead: removable,
           keep (with the reason), could not tell
  redate   move a set's review-by date, recording the reason
  relocate move evidence or a release input from the root to the store; dry run
           unless --apply; the old path becomes a link
  retire   delete scratch, archive evidence; dry run unless --apply; appends
           the old path's answer to <root>/PATH-MAP.jsonl;
           --worktrees LIST removes the worktrees a report listed as removable
  resolve  answer for a cited _artifacts path: live set, or where it went

Examples:
  agentops artifacts new myrepo w12-frames --class scratch \\
      --outcome W-12 --regenerate "make frames OUT=\\$DIR"
  agentops artifacts report
  agentops artifacts report --json --output /tmp/artifacts-report.json
  agentops artifacts redate _artifacts/myrepo/w12-frames \\
      --review-by 2026-12-31 --reason "W-12 review moved"
  agentops artifacts retire _artifacts/myrepo/w12-frames --apply
  agentops artifacts resolve _artifacts/myrepo/w12-frames/f0001.png
  agentops artifacts report --worktrees --output /tmp/worktrees.json
  agentops artifacts retire --worktrees /tmp/worktrees.json --apply --confirm ID

The root is $AGENTOPS_ARTIFACTS_DIR or /projects/dev/_artifacts; --root overrides.
Exit status: 0 success, 1 refused / attention / not found, 2 usage error.
"""

from __future__ import annotations

import argparse
import difflib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

SCHEMA = "agentops-artifact-set/v1"
REPORT_SCHEMA = "agentops-artifacts-report/v1"
MAP_SCHEMA = "agentops-artifact-path-map/v1"
WORKTREES_SCHEMA = "agentops-worktrees-report/v1"
MANIFEST = "artifact-set.json"
PATH_MAP = "PATH-MAP.jsonl"
CACHEDIR_TAG = "CACHEDIR.TAG"
TAG_SIGNATURE = "Signature: 8a477f597d28d172789f06886806bc55"
DEFAULT_ROOT = "/projects/dev/_artifacts"
CLASSES = ("scratch", "evidence", "release-input")
REVIEW_DAYS = {"scratch": 14, "evidence": 90, "release-input": 180}
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# POSIX ERE for git grep; the left boundary keeps `foo_artifacts/` out (the prefix is stripped).
CITATION_ERE = r"(^|[^A-Za-z0-9_.-])_artifacts/[A-Za-z0-9._@+-]+(/[A-Za-z0-9._@+-]+)?"
TEMP_DIRS = ("/tmp", "/var/tmp")
STORE_MOUNT = "/media"
DEFAULT_STORE = "/media/project-artifact-archive/sets"
# Rebuildable directories that do not belong in evidence or a release input.
CACHE_DIRS = (".venv", "node_modules", "target", ".tooling", "__pycache__", ".cache",
              "*-cache", "*_cache")
GIB = 1 << 30
MIB = 1 << 20
COMMANDS = ("new", "report", "redate", "relocate", "retire", "resolve")


class Refused(Exception):
    """A request the tool declines; exit 1 with the message."""


# ---------------------------------------------------------------- helpers

def utcnow() -> datetime:
    fixed = os.environ.get("AGENTOPS_ARTIFACTS_NOW")  # tests pin the clock
    if fixed:
        return datetime.fromisoformat(fixed.replace("Z", "+00:00"))
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_root() -> Path:
    return Path(os.environ.get("AGENTOPS_ARTIFACTS_DIR") or DEFAULT_ROOT)


def store_home(root: Path) -> Path | None:
    """Where evidence and release inputs live, linked from the root; None keeps them in the root.

    AGENTOPS_ARTIFACTS_STORE names it (empty: none). The default applies only to the default
    root and only while its disk is mounted, so nothing lands on the filesystem beneath it.
    """
    named = os.environ.get("AGENTOPS_ARTIFACTS_STORE")
    if named is not None:
        return Path(named) if named else None
    return Path(DEFAULT_STORE) if str(root) == DEFAULT_ROOT and os.path.ismount(STORE_MOUNT) else None


def stored(root: Path, path: Path) -> bool:
    """True when `path` (<root>/<repo>/<set>) is the store's own link: it points at exactly
    <store>/<repo>/<set>. Any other symlink is not a set."""
    store = store_home(root)
    return (store is not None and path.is_symlink() and path.is_dir() and not path.parent.is_symlink()
            and os.path.realpath(path) == os.path.join(os.path.realpath(store), *path.relative_to(root).parts))


def rel(root: Path, path: Path) -> str:
    """`_artifacts/<repo>/<set>` form used in manifests, citations and the path map."""
    return f"{root.name}/{path.relative_to(root).as_posix()}" if path != root else root.name


def resolve_set_path(root: Path, text: str) -> Path:
    """Accept an absolute path, a path relative to cwd, or the `_artifacts/...` form."""
    candidate = Path(text)
    if not candidate.is_absolute():
        prefix = root.name + "/"
        candidate = root / text[len(prefix):] if text.startswith(prefix) else Path.cwd() / text
    candidate = Path(os.path.normpath(candidate))
    try:
        candidate.relative_to(root)
    except ValueError:
        raise Refused(f"{text} is not under {root}") from None
    return candidate


def atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load_schema() -> dict:
    return json.loads((Path(__file__).resolve().parent.parent / "schemas" / "artifact-set.v1.schema.json")
                      .read_text(encoding="utf-8"))


def validate_manifest(doc: object) -> list[str]:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import schema_check  # local, dependency-free JSON Schema subset checker
    return schema_check.validate(doc, load_schema())


def read_manifest(path: Path) -> tuple[dict | None, list[str]]:
    try:
        doc = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, ["no manifest"]
    except (OSError, ValueError) as exc:
        return None, [f"unreadable manifest: {exc}"]
    problems = validate_manifest(doc)
    if not problems:
        try:
            date.fromisoformat(doc["review_by"])
            datetime.fromisoformat(doc["created_at"].replace("Z", "+00:00"))
        except ValueError as exc:
            problems = [f"bad date: {exc}"]
    return doc, problems


# ------------------------------------------------------------- filesystem

def mount_of(path: Path) -> tuple[str, str]:
    """(mount point, filesystem type) of the mount holding `path`."""
    real = os.path.realpath(path)
    best = ("/", "unknown")
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return best
    for line in lines:
        left, _, right = line.partition(" - ")
        point = left.split()[4].replace("\\040", " ")
        if (real == point or real.startswith(point.rstrip("/") + "/")) and len(point) >= len(best[0]):
            best = (point, right.split()[0])
    return best


def is_btrfs(path: Path) -> bool:
    return mount_of(path)[1] == "btrfs"


def snapshot_exposed(path: Path) -> bool | None:
    """True when a snapshot of the enclosing mounted subvolume would capture `path`.

    A nested Btrfs subvolume has its own st_dev; a snapshot of the parent holds an
    empty placeholder in its place. None when the filesystem is not Btrfs.
    """
    point, fstype = mount_of(path)
    if fstype != "btrfs":
        return None
    return os.stat(path).st_dev == os.stat(point).st_dev


def backup_exposed(path: Path) -> bool:
    """False when a valid CACHEDIR.TAG makes restic --exclude-caches skip the directory."""
    try:
        with open(path / CACHEDIR_TAG, "rb") as handle:
            return not handle.read(len(TAG_SIGNATURE)).decode("ascii", "replace") == TAG_SIGNATURE
    except OSError:
        return True


def write_cachedir_tag(path: Path) -> None:
    (path / CACHEDIR_TAG).write_text(
        f"{TAG_SIGNATURE}\n# agentops scratch artifact set: regenerable, excluded from backups.\n"
        "# See artifact-set.json for how to regenerate it.\n", encoding="utf-8")


def create_scratch_dir(path: Path) -> str:
    """A nested subvolume on Btrfs (no sudo needed); a plain directory elsewhere."""
    if is_btrfs(path.parent):
        btrfs = shutil.which("btrfs")
        if not btrfs:
            raise Refused("btrfs-progs not on PATH: cannot create the scratch subvolume")
        proc = subprocess.run([btrfs, "subvolume", "create", str(path)], capture_output=True, text=True)
        if proc.returncode:
            raise Refused(f"btrfs subvolume create failed: {proc.stderr.strip()}")
        return "subvolume"
    path.mkdir()
    return "directory"


def sizes(root: Path) -> dict[Path, int]:
    """Apparent-allocation sizes of every entry at depth 1 and 2, one du pass."""
    # -D: a root that is a link to another disk is measured, not the link.
    proc = subprocess.run(["du", "-aD", "--max-depth=2", "--block-size=1", str(root)],
                          capture_output=True, text=True, errors="surrogateescape")
    out: dict[Path, int] = {}
    for line in proc.stdout.splitlines():
        size, _, name = line.partition("\t")
        if size.isdigit():
            out[Path(name)] = int(size)
    return out


def tree_size(path: Path) -> int | None:
    """Allocated size of one tree, following `path` itself when it is a link."""
    proc = subprocess.run(["du", "-sD", "--block-size=1", str(path)], capture_output=True, text=True,
                          errors="surrogateescape")
    size = proc.stdout.partition("\t")[0]
    return int(size) if size.isdigit() else None


def caches_in(path: Path) -> int:
    """Bytes in directories near the top of a set that look rebuildable: by name, or tagged."""
    names = [arg for name in CACHE_DIRS for arg in ("-o", "-name", name)][1:]
    dirs = subprocess.run(["find", "-H", str(path), "-mindepth", "1", "-maxdepth", "4", "-type", "d",
                           "(", *names, ")", "-print0", "-prune"], capture_output=True).stdout
    tags = subprocess.run(["find", "-H", str(path), "-mindepth", "2", "-maxdepth", "4", "-type", "f",
                           "-name", CACHEDIR_TAG, "-printf", "%h\\0"], capture_output=True).stdout
    found = sorted({Path(os.fsdecode(raw)) for raw in (dirs + tags).split(b"\0") if raw})
    outer = [p for p in found if not any(parent in found for parent in p.parents)]
    return sum(tree_size(p) or 0 for p in outer)


def exclusive_size(path: Path) -> int | None:
    """Bytes only this path holds (not shared with snapshots or reflinks), per btrfs."""
    btrfs = shutil.which("btrfs")
    if not btrfs or not is_btrfs(path):
        return None
    try:
        proc = subprocess.run([btrfs, "filesystem", "du", "-s", "--raw", str(path)],
                              capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return None
    rows = proc.stdout.strip().splitlines()
    if proc.returncode or len(rows) < 2:
        return None
    fields = rows[-1].split()
    return int(fields[1]) if len(fields) > 2 and fields[1].isdigit() else None


# -------------------------------------------------------------- git views

def repos(dev_root: Path) -> list[Path]:
    """Git repositories directly under the dev root (worktrees and their parents excluded)."""
    try:
        return sorted(p for p in dev_root.iterdir() if (p / ".git").is_dir())
    except OSError:
        return []


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          errors="surrogateescape")
    return proc.stdout if proc.returncode in (0, 1) else ""


def grep(repo: Path, label: str, failed: list[str] | None, *args: str) -> list[str]:
    """`git grep` output lines. A grep that fails (not merely finds nothing) is noted in
    `failed`: its silence does not mean there is no match."""
    proc = subprocess.run(["git", "-C", str(repo), "grep", *args], capture_output=True, text=True,
                          errors="surrogateescape")
    if proc.returncode in (0, 1):
        return proc.stdout.splitlines()
    if failed is not None:
        why = (proc.stderr.strip().splitlines() or [f"exit {proc.returncode}"])[-1]
        failed.append(f"{label} ({why})")
    return []


def listed_worktrees(repo: Path) -> list[Path]:
    """Existing worktrees `git worktree list` names for a repository (main checkout first)."""
    out = []
    for block in git(repo, "worktree", "list", "--porcelain").split("\n\n"):
        line = next((ln for ln in block.splitlines() if ln.startswith("worktree ")), None)
        if line and Path(line[len("worktree "):]).is_dir():
            out.append(Path(line[len("worktree "):]))
    return out


def worktrees_under(dev_root: Path, base: Path) -> list[dict]:
    """Worktrees inside `base`: those the dev root's repositories register, plus any directory
    holding a `.git` file (`gitdir: ...`), which also catches repositories living elsewhere."""
    found: dict[str, dict] = {}
    for repo in repos(dev_root):
        for path in listed_worktrees(repo):
            if path.is_relative_to(base):
                found[os.path.realpath(path)] = {"path": str(path), "repo": repo.name,
                                                 "admin": admin_dir(path)}
    home = os.path.realpath(base)
    # -H: a stored set is reached through its link.
    proc = subprocess.run(["find", "-H", str(base), "(", "-name", ".git", "-type", "d", "-prune", ")",
                           "-o", "(", "-name", ".git", "-type", "f", "-print", ")"],
                          capture_output=True, text=True, errors="surrogateescape")
    for line in proc.stdout.splitlines():
        path = Path(line).parent
        if os.path.realpath(path) in found:
            continue
        admin = admin_dir(path)
        # Not a worktree of anything outside the set: uv's empty `.git` markers, and test
        # fixtures whose repository sits in the artifacts root with them.
        if admin == str(path) or Path(os.path.realpath(admin)).is_relative_to(home):
            continue
        parts = Path(admin).parts
        repo = parts[-4] if len(parts) >= 4 and parts[-3:-1] == (".git", "worktrees") else "unknown"
        found[os.path.realpath(path)] = {"path": str(path), "repo": repo, "admin": admin}
    return sorted(found.values(), key=lambda w: w["path"])


def checkouts(dev_root: Path, root: Path) -> list[tuple[str, Path]]:
    """(label, path) of every main checkout and registered worktree of the dev root's
    repositories outside the artifacts root, so citations on unmerged branches count."""
    seen, out = set(), []
    for repo in repos(dev_root):
        for path in [repo, *listed_worktrees(repo)]:
            real = os.path.realpath(path)
            if real in seen or Path(real).is_relative_to(os.path.realpath(root)):
                continue
            seen.add(real)
            out.append((str(path.relative_to(dev_root)) if path.is_relative_to(dev_root) else str(path),
                        path))
    return out


def admin_dir(worktree: Path) -> str:
    """The `<repo>/.git/worktrees/<name>` directory `git worktree add` created for it."""
    try:
        text = (worktree / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return str(worktree)
    return text[len("gitdir: "):] if text.startswith("gitdir: ") else str(worktree)


def children_created(directory: Path) -> dict[Path, tuple[float, str]]:
    """Creation time (as `created`) of each entry directly in `directory`."""
    try:
        names = [str(directory / name) for name in os.listdir(directory)]
    except OSError:
        return {}
    return {Path(k): v for k, v in created(names).items()}


def created(paths: list[str]) -> dict[str, tuple[float, str]]:
    """path -> (creation time, basis). Birth time from statx (`stat -c %W`); mtime when the
    filesystem does not record birth. Birth time is the test because a legacy directory that
    gains files after the cutoff keeps its birth time, while its mtime moves."""
    out: dict[str, tuple[float, str]] = {}
    for start in range(0, len(paths), 1000):
        chunk = paths[start:start + 1000]
        proc = subprocess.run(["stat", "-c", "%W %n", "--", *chunk], capture_output=True, text=True,
                              errors="surrogateescape")
        for line in proc.stdout.splitlines():
            birth, _, name = line.partition(" ")
            if birth.isdigit() and int(birth) > 0:
                out[name] = (float(birth), "birth")
    for path in paths:
        if path not in out:
            try:
                out[path] = (os.stat(path).st_mtime, "mtime")
            except OSError:
                out[path] = (0.0, "unknown")
    return out


def parse_cutoff(text: str) -> datetime:
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def citations(dev_root: Path, root: Path, failed: list[str] | None = None) -> list[dict]:
    """Every `_artifacts/<a>[/<b>]` mention in tracked files of every checkout (main and
    registered worktrees) of the dev root's repositories."""
    found = []
    for label, path in checkouts(dev_root, root):
        for line in grep(path, label, failed, "-I", "-o", "-E", CITATION_ERE):
            file, _, match = line.partition(":")
            if "_artifacts/" in match:
                found.append({"repo": label, "file": file, "target": match[match.index("_artifacts/"):]})
    return found


def cites(target: str, cited: str) -> bool:
    """`cited` (`_artifacts/a[/b]`) names `target` (`_artifacts/a/b`) or something inside it."""
    # rstrip: a full stop that ends the sentence is matched as part of the path.
    return target in (cited, cited.rstrip(".")) or cited.startswith(target + "/")


def summarize_citations(rows: list[dict]) -> list[dict]:
    counts: dict[tuple[str, str], int] = {}
    for row in rows:
        key = (row["repo"], row["file"])
        counts[key] = counts.get(key, 0) + 1
    return [{"repo": r, "file": f, "count": n} for (r, f), n in sorted(counts.items())]


# ------------------------------------------------------------- path map

def read_path_map(root: Path) -> dict[str, dict]:
    entries: dict[str, dict] = {}
    try:
        lines = (root / PATH_MAP).read_text(encoding="utf-8").splitlines()
    except OSError:
        return entries
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("old_path"), str):
            entries[entry["old_path"]] = entry  # the latest line for a path wins
    return entries


def append_path_map(root: Path, entry: dict) -> None:
    with open(root / PATH_MAP, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


# ----------------------------------------------------------------- report

def classify(root: Path, dev_root: Path) -> tuple[list[Path], list[tuple[Path, str]]]:
    """(managed set dirs, [(unmanaged entry, reason)]) at depth 1 and 2. A directory that
    cannot be listed and searched is unmanaged and `unreadable`."""
    repo_names = {p.name for p in repos(dev_root)}
    sets, unmanaged = [], []

    def declared(path: Path) -> bool:
        return os.path.exists(path / MANIFEST)  # False, not an exception, when it cannot be read

    def unreadable(path: Path) -> bool:
        return os.path.isdir(path) and not os.access(path, os.R_OK | os.X_OK)

    for top in sorted(root.iterdir()) if root.is_dir() else []:
        if top.name in (PATH_MAP,) or top.name.startswith(f".{PATH_MAP}"):
            continue
        if not top.is_symlink() and unreadable(top):
            unmanaged.append((top, "unreadable"))
            continue
        if top.is_dir() and not top.is_symlink() and declared(top):
            sets.append(top)
            continue
        children = sorted(top.iterdir()) if top.is_dir() and not top.is_symlink() else []
        if top.name in repo_names or any(declared(c) for c in children if c.is_dir()):
            for child in children:
                if (child.is_dir() and (not child.is_symlink() or stored(root, child))
                        and declared(child)):
                    sets.append(child)
                else:
                    unmanaged.append((child, "unreadable" if unreadable(child) else "no manifest"))
        else:
            unmanaged.append((top, "outside the <repo>/<set> layout"))
    return sets, unmanaged


def review_status(review_by: str, today: date) -> str:
    due = date.fromisoformat(review_by)
    return "overdue" if today > due else "due-soon" if (due - today).days <= 3 else "ok"


def build_report(root: Path, *, list_min: int, attention_bytes: int, exclusive: bool,
                 with_citations: bool, legacy_before: datetime | None = None,
                 local_bytes: int = 5 * GIB, cache_bytes: int = GIB) -> dict:
    now = utcnow()
    dev_root = root.parent
    sets, unmanaged = classify(root, dev_root)
    size_of = sizes(root) if root.is_dir() else {}
    linked = [p for p in sets if p.is_symlink()]
    size_of.update({p: tree_size(p) for p in linked})
    worktrees = worktrees_under(dev_root, root)
    known = {os.path.realpath(w["path"]) for w in worktrees}
    for path in linked:
        worktrees += [w for w in worktrees_under(dev_root, path)
                      if os.path.realpath(w["path"]) not in known]
    has_store = store_home(root) is not None
    cited = citations(dev_root, root) if with_citations else []
    retired = read_path_map(root)

    def inside(path: Path) -> tuple[list[str], list[dict]]:
        key = rel(root, path)
        wts = [w["path"] for w in worktrees if Path(w["path"]).is_relative_to(path)]
        return wts, summarize_citations([c for c in cited if cites(key, c["target"])])

    attention: list[dict] = []
    if not root.is_dir():  # a mistyped root or an unmounted disk is not a clean tree
        attention.append({"code": "root-missing", "path": root.name,
                          "detail": f"{root} is not a directory, so nothing was looked at"})
    set_rows = []
    for path in sets:
        doc, problems = read_manifest(path)
        if problems:
            unmanaged.append((path, "invalid manifest: " + "; ".join(problems[:3])))
            continue
        wts, refs = inside(path)
        row = {
            "path": rel(root, path), "class": doc["class"], "owner": doc["owner"],
            "created_at": doc["created_at"], "review_by": doc["review_by"],
            "review_status": review_status(doc["review_by"], now.date()),
            "age_days": (now - datetime.fromisoformat(doc["created_at"].replace("Z", "+00:00"))).days,
            "size_bytes": size_of.get(path),
            "exclusive_bytes": exclusive_size(path) if exclusive else None,
            "snapshot_exposed": snapshot_exposed(path), "backup_exposed": backup_exposed(path),
            "regenerate": doc.get("regenerate"), "not_regenerable": doc.get("not_regenerable"),
            "worktrees": wts, "citations": refs, "stored": path.is_symlink(),
        }
        row["cache_bytes"] = (caches_in(path) if doc["class"] != "scratch"
                              and (row["size_bytes"] or 0) >= cache_bytes else 0)
        set_rows.append(row)
        if (has_store and doc["class"] != "scratch" and not row["stored"]
                and (row["size_bytes"] or 0) >= local_bytes):
            attention.append({"code": "large-local-set", "path": row["path"],
                              "detail": f"{human(row['size_bytes'])} of {doc['class']} outside the store "
                                        "(`agentops artifacts relocate` moves it)"})
        if row["cache_bytes"] >= cache_bytes:
            attention.append({"code": "cache-in-durable-set", "path": row["path"],
                              "detail": f"{human(row['cache_bytes'])} of caches in {doc['class']}; "
                                        "rebuildable files belong in a scratch set"})
        if row["review_status"] == "overdue":
            attention.append({"code": "review-overdue", "path": row["path"],
                              "detail": f"review-by {row['review_by']} has passed"})
        if doc["class"] == "scratch" and (row["snapshot_exposed"] or row["backup_exposed"]):
            what = [w for w, bad in (("snapshots", row["snapshot_exposed"]),
                                     ("backups", row["backup_exposed"])) if bad]
            attention.append({"code": "scratch-exposed", "path": row["path"],
                              "detail": "scratch captured by " + " and ".join(what)})

    # Entries and worktrees that predate the rollout cutoff are legacy: listed, never attention.
    born = created([str(p) for p, _ in unmanaged] + [w["admin"] for w in worktrees])

    def legacy(path: str) -> bool:
        return legacy_before is not None and born[path][0] < legacy_before.timestamp()

    # A legacy directory outside the layout is judged child by child, so new bulk put inside
    # it after the cutoff still counts (repository directories are already judged that way).
    entries: list[tuple[Path, str, int]] = []
    for path, reason in sorted(unmanaged):
        size = size_of.get(path) or 0
        if (legacy_before and reason.startswith("outside") and path.is_dir() and not path.is_symlink()
                and legacy(str(path))):
            for child, when in children_created(path).items():
                if when[0] >= legacy_before.timestamp():
                    born[str(child)] = when
                    entries.append((child, "new inside a legacy directory", size_of.get(child) or 0))
                    size -= size_of.get(child) or 0
        entries.append((path, reason, size))

    unmanaged_rows, unmanaged_total, legacy_total = [], 0, 0
    for path, reason, size in sorted(entries):
        old = legacy(str(path))
        if old:
            legacy_total += size
        else:
            unmanaged_total += size
        wts, refs = inside(path) if path.is_dir() else ([], [])
        if reason == "unreadable" and not old:
            attention.append({"code": "unreadable", "path": rel(root, path),
                              "detail": "cannot be read, so its size and contents are unknown"})
        if size < list_min and not wts and reason != "unreadable":
            continue
        when, basis = born[str(path)]
        unmanaged_rows.append({
            "path": rel(root, path), "reason": reason, "size_bytes": size, "legacy": old,
            "created_at": iso(datetime.fromtimestamp(when, timezone.utc)), "created_basis": basis,
            "exclusive_bytes": exclusive_size(path) if exclusive else None,
            "snapshot_exposed": snapshot_exposed(path), "backup_exposed": backup_exposed(path)
            if path.is_dir() else True, "worktrees": wts, "citations": refs,
        })
    if unmanaged_total >= attention_bytes:
        attention.append({"code": "unmanaged-bulk", "path": root.name,
                          "detail": f"{human(unmanaged_total)} without a manifest "
                                    f"(threshold {human(attention_bytes)})"})
    for wt in worktrees:
        when, basis = born[wt["admin"]]
        wt.update(registered_at=iso(datetime.fromtimestamp(when, timezone.utc)),
                  registered_basis=basis, legacy=legacy(wt["admin"]))
        if not wt["legacy"]:
            attention.append({"code": "worktree-under-artifacts", "path": rel(root, Path(wt["path"])),
                              "detail": f"registered worktree of {wt['repo']}; move it with "
                                        "`git worktree move` or remove it with `git worktree remove`"})

    dangling = sorted(t for t in {c["target"] for c in cited} if not os.path.exists(dev_root / t)
                      and not any(cites(old, t) for old in retired))
    return {
        "schema": REPORT_SCHEMA, "root": str(root), "generated_at": iso(now),
        "status": "attention" if attention else "healthy",
        "thresholds": {"unmanaged_list_bytes": list_min, "unmanaged_attention_bytes": attention_bytes,
                       "review_due_soon_days": 3, "local_attention_bytes": local_bytes,
                       "cache_attention_bytes": cache_bytes,
                       "legacy_before": iso(legacy_before) if legacy_before else None},
        "attention": attention, "sets": set_rows, "unmanaged": unmanaged_rows,
        "unmanaged_total_bytes": unmanaged_total, "legacy_total_bytes": legacy_total,
        "worktrees_under_root": worktrees,
        "retired_paths": len(retired), "dangling_citations": dangling if with_citations else None,
    }


def human(n: int | None) -> str:
    if n is None:
        return "?"
    for unit, size in (("TiB", 1 << 40), ("GiB", GIB), ("MiB", MIB), ("KiB", 1 << 10)):
        if n >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n} B"


def exposure(row: dict) -> str:
    snap = {True: "snap", False: "", None: "snap?"}[row["snapshot_exposed"]]
    return ",".join(x for x in (snap, "backup" if row["backup_exposed"] else "") if x) or "none"


def render_report(doc: dict, limit: int) -> str:
    lines = [f"artifacts: {doc['status']} ({len(doc['sets'])} sets, {len(doc['unmanaged'])} unmanaged "
             f"entries listed, {human(doc['unmanaged_total_bytes'])} unmanaged and "
             f"{human(doc['legacy_total_bytes'])} legacy in total) under {doc['root']}"]
    for item in doc["attention"]:
        lines.append(f"  attention {item['code']}: {item['path']} - {item['detail']}")
    if doc["sets"]:
        lines.append("sets (size / exclusive, class, owner, age, review-by, exposed, worktrees, citations):")
        for row in sorted(doc["sets"], key=lambda r: -(r["size_bytes"] or 0)):
            owner = row["owner"]["outcome"]
            lines.append(f"  {row['path']}  {human(row['size_bytes'])} / {human(row['exclusive_bytes'])}  "
                         f"{row['class']}  {owner}  {row['age_days']}d  {row['review_by']} "
                         f"{row['review_status']}  exposed={exposure(row)}  wt={len(row['worktrees'])}  "
                         f"cited={sum(c['count'] for c in row['citations'])}")
    if doc["unmanaged"]:
        rows = sorted(doc["unmanaged"], key=lambda r: -r["size_bytes"])
        lines.append(f"unmanaged over {human(doc['thresholds']['unmanaged_list_bytes'])} "
                     "(size / exclusive, exposed, worktrees, citations):")
        for row in rows[:limit]:
            lines.append(f"  {row['path']}{'  legacy' if row['legacy'] else ''}  {human(row['size_bytes'])}"
                         f" / {human(row['exclusive_bytes'])}  "
                         f"exposed={exposure(row)}  wt={len(row['worktrees'])}  "
                         f"cited={sum(c['count'] for c in row['citations'])}")
        if len(rows) > limit:
            lines.append(f"  ... {len(rows) - limit} more (--limit 0 or --json lists all)")
    old_wts = [w for w in doc["worktrees_under_root"] if w.get("legacy")]
    if old_wts:
        lines.append(f"legacy worktrees under the root (before the cutoff, no attention): {len(old_wts)}")
    if doc["dangling_citations"]:
        lines.append(f"citations to missing paths with no path-map answer: {len(doc['dangling_citations'])} "
                     "(--json lists them)")
    lines.append("next: agentops artifacts retire <set> (dry run) | agentops artifacts new --help")
    return "\n".join(printable(line) for line in lines)


# --------------------------------------------------------------- commands

def cmd_new(args: argparse.Namespace) -> int:
    root = args.root
    for label, value in (("repo", args.repo), ("set", args.name)):
        if not NAME.match(value):
            raise Refused(f"{label} name {value!r} must match {NAME.pattern}")
    if args.cls == "scratch" and not (args.regenerate or args.not_regenerable):
        raise Refused("a scratch set needs --regenerate CMD or --not-regenerable REASON")
    if args.regenerate and args.not_regenerable:
        raise Refused("give --regenerate or --not-regenerable, not both")
    review_by = args.review_by or (utcnow().date() + timedelta(days=args.days or REVIEW_DAYS[args.cls])).isoformat()
    date.fromisoformat(review_by)
    path = root / args.repo / args.name
    manifest = {
        "schema": SCHEMA, "path": rel(root, path), "class": args.cls,
        "owner": {"repo": args.repo, "outcome": args.outcome, "session": args.session},
        "created_at": iso(utcnow()), "review_by": review_by, "purpose": args.purpose,
        "regenerate": args.regenerate, "not_regenerable": args.not_regenerable, "revisions": [],
    }
    if problems := validate_manifest(manifest):
        raise Refused("manifest would be invalid: " + "; ".join(problems))
    if path.exists() or path.is_symlink():
        raise Refused(f"{path} exists; choose another set name")
    if not root.is_dir():
        raise Refused(f"artifacts root {root} does not exist")
    (root / args.repo).mkdir(exist_ok=True)
    if (root / args.repo).is_symlink() or os.path.realpath(root / args.repo) != os.path.join(
            os.path.realpath(root), args.repo):
        raise Refused(f"{root / args.repo} is a symlink; sets live in real directories under the root")
    store = None if args.cls == "scratch" or args.local else store_home(root)
    if args.cls == "scratch":
        kind = create_scratch_dir(path)
    elif store:
        target = store / args.repo / args.name
        if target.exists() or target.is_symlink():
            raise Refused(f"{target} exists in the store; choose another set name")
        target.mkdir(parents=True)
        path.symlink_to(target)
        kind = "stored"
    else:
        path.mkdir()
        kind = "directory"
        if not args.local and str(root) == DEFAULT_ROOT:
            print(f"warning: {STORE_MOUNT} is not mounted, so this set is on the root's filesystem; "
                  "`agentops artifacts relocate` moves it later", file=sys.stderr)
    if args.cls == "scratch":
        write_cachedir_tag(path)
    atomic_write(path / MANIFEST, json.dumps(manifest, indent=2) + "\n")
    if args.json:
        print(json.dumps({**manifest, "created_as": kind, "abs_path": str(path)}, indent=2))
    else:
        print(path)
        if args.cls == "scratch" and snapshot_exposed(path):
            print("warning: this scratch set is inside the parent's snapshots (not a subvolume)",
                  file=sys.stderr)
        print(f"next: write outputs there; at closeout `agentops artifacts retire {rel(root, path)}`",
              file=sys.stderr)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    if args.worktrees:
        return cmd_report_worktrees(args)
    if args.repo:
        raise ValueError("--repo goes with --worktrees")
    doc = build_report(args.root, list_min=int(args.unmanaged_list_mib * MIB),
                       attention_bytes=int(args.unmanaged_attention_gib * GIB),
                       exclusive=not args.no_exclusive, with_citations=not args.no_citations,
                       legacy_before=parse_cutoff(args.legacy_before) if args.legacy_before else None,
                       local_bytes=int(args.local_attention_gib * GIB),
                       cache_bytes=int(args.cache_attention_gib * GIB))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(args.output, json.dumps(doc, indent=2) + "\n")
    print(json.dumps(doc, indent=2) if args.json else render_report(doc, args.limit or 10 ** 9))
    return 1 if args.check and doc["status"] != "healthy" else 0


def managed(root: Path, text: str) -> tuple[Path, dict]:
    """A declared set at exactly <root>/<repo>/<set>: a real directory, or the store's link."""
    path = resolve_set_path(root, text)
    parts = path.relative_to(root).parts
    if len(parts) != 2 or not all(NAME.match(part) for part in parts):
        raise Refused(f"{text} is not an artifact set path (_artifacts/<repo>/<set>)")
    if not stored(root, path) and (
            any(p.is_symlink() for p in (root / parts[0], path))
            or os.path.realpath(path) != os.path.join(os.path.realpath(root), *parts)):
        raise Refused(f"{rel(root, path)} goes through a symlink; refusing to act outside the root")
    if not path.is_dir():
        raise Refused(f"{rel(root, path)} is not a directory")
    doc, problems = read_manifest(path)
    if problems:
        raise Refused(f"{rel(root, path)} is unmanaged ({'; '.join(problems[:3])}); legacy directories "
                      "are left to the cleanup, and this tool only acts on declared sets")
    if doc["path"] != rel(root, path):
        raise Refused(f"{rel(root, path)}: its manifest names {doc['path']}; refusing a moved set")
    return path, doc


def cmd_redate(args: argparse.Namespace) -> int:
    path, doc = managed(args.root, args.path)
    date.fromisoformat(args.review_by)
    doc.setdefault("revisions", []).append(
        {"at": iso(utcnow()), "review_by_was": doc["review_by"], "review_by": args.review_by,
         "reason": args.reason})
    doc["review_by"] = args.review_by
    if problems := validate_manifest(doc):
        raise Refused("manifest would be invalid: " + "; ".join(problems))
    atomic_write(path / MANIFEST, json.dumps(doc, indent=2) + "\n")
    print(f"{doc['path']}: review-by {args.review_by} ({args.reason})")
    return 0


def cmd_relocate(args: argparse.Namespace) -> int:
    """Move a set in the root to the store: copy, verify every file, then link the old path."""
    root = args.root
    path, doc = managed(root, args.path)
    key, store = rel(root, path), store_home(root)
    if path.is_symlink():
        raise Refused(f"{key} is already in the store")
    if doc["class"] == "scratch":
        raise Refused(f"{key} is scratch: it stays in the root, outside snapshots, until it is retired")
    if store is None:
        raise Refused(f"no store: {STORE_MOUNT} is not mounted, or AGENTOPS_ARTIFACTS_STORE is empty")
    if wts := worktrees_under(root.parent, path):
        raise Refused(f"{key} holds registered worktree(s) {', '.join(w['path'] for w in wts)}")
    target = store.joinpath(*path.relative_to(root).parts)
    old = path.with_name(f".{path.name}.relocated")
    for taken in (target, old):
        if taken.exists() or taken.is_symlink():
            raise Refused(f"{taken} exists")
    if not args.apply:
        print(f"dry run: {key} ({doc['class']}, {human(tree_size(path))}) would move to {target}, "
              f"with a link at the old path\nnext: rerun with --apply")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(["cp", "-a", "--", str(path), str(target)], capture_output=True, text=True)
    if proc.returncode or listing(path) != listing(target):
        if target.exists():
            remove_tree(target)
        raise Refused(f"copy of {key} failed or changed while it ran; nothing moved. {proc.stderr[:300]}")
    os.rename(path, old)
    try:
        path.symlink_to(target)
    except OSError:
        os.rename(old, path)
        raise
    remove_tree(old)
    print(f"{key}: moved to {target}")
    return 0


def listing(path: Path) -> dict[str, tuple]:
    """Every entry of a tree with its type and content (hash, or link target)."""
    hashes, out = file_hashes(path, everything=True), {}
    for item in path.rglob("*"):
        name = item.relative_to(path).as_posix()
        out[name] = (("link", os.readlink(item)) if item.is_symlink() else
                     ("file", hashes.get(name)) if item.is_file() else ("other", item.lstat().st_mode))
    return out


def file_hashes(path: Path, everything: bool = False) -> dict[str, str]:
    out = {}
    path = path.resolve()
    for file in sorted(p for p in path.rglob("*") if p.is_file() and not p.is_symlink()):
        if not everything and file.name in (MANIFEST, CACHEDIR_TAG) and file.parent == path:
            continue
        digest = hashlib.sha256()
        with open(file, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        out[file.relative_to(path).as_posix()] = digest.hexdigest()
    return out


def hash_references(dev_root: Path, root: Path, hashes: list[str],
                    failed: list[str] | None = None) -> list[dict]:
    if not hashes:
        return []
    found = []
    pattern = [arg for h in hashes for arg in ("-e", h)]
    for label, path in checkouts(dev_root, root):
        for file in grep(path, label, failed, "-I", "-l", "-F", *pattern):
            found.append({"repo": label, "file": file})
    return found


def archive_target(root: Path, path: Path, directory: str) -> Path:
    """`<directory>/<set>`, refusing homes that are not durable: the artifacts root (and so the
    set itself) and temporary directories."""
    base = Path(os.path.realpath(directory))
    temps = () if os.environ.get("AGENTOPS_ARTIFACTS_ALLOW_TMP_ARCHIVE") else TEMP_DIRS  # tests only
    for bad in (os.path.realpath(root), os.path.realpath(path), *map(os.path.realpath, temps)):
        if base == Path(bad) or base.is_relative_to(bad):
            raise Refused(f"--archive-to {directory} is inside {bad}; name a durable home")
    target = base / path.name
    if target.exists() or target.is_symlink():
        raise Refused(f"archive target {target} exists")
    return target


def remove_tree(path: Path) -> None:
    """Delete a set as its owner: a nested subvolume goes once it is empty (Linux >= 4.18).
    A stored set goes with its link."""
    if path.is_symlink():
        remove_tree(path.resolve())
        path.unlink()
        return
    for dirpath, _dirs, _files in os.walk(path):
        if not os.access(dirpath, os.W_OK | os.X_OK | os.R_OK):
            os.chmod(dirpath, 0o700)  # read-only package payloads; the owner may always chmod
    shutil.rmtree(path)


# -------------------------------------------------------------- worktrees

def worktree_checks():
    if (here := str(Path(__file__).resolve().parent)) not in sys.path:
        sys.path.insert(0, here)
    import artifact_worktrees
    return artifact_worktrees


def survey(root: Path, idle_days: float, only: list[str] | None = None):
    """The worktree checks over the dev root's repositories (all, or the named ones)."""
    if not 0 <= idle_days < float("inf"):
        raise ValueError("--idle-days must be a number of days, 0 or more")
    found = repos(root.parent)
    if missing := sorted(set(only or []) - {p.name for p in found}):
        raise Refused(f"no repository {', '.join(missing)} under {root.parent}")
    return worktree_checks().Survey([p for p in found if not only or p.name in only], idle_days=idle_days)


def printable(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text)


def cmd_report_worktrees(args: argparse.Namespace) -> int:
    if args.check or args.legacy_before:
        raise ValueError("--check and --legacy-before are for artifact sets, not --worktrees")
    wt = worktree_checks()
    look = survey(args.root, args.idle_days, args.repo)
    rows, unread = look.scan()
    lists = {state: [r for r in rows if r.state == state] for state in ("removable", "keep", "unknown")}
    if not args.no_size:
        wt.measure(lists["removable"], args.size_seconds)
    ident = wt.list_id([r.confirmed() for r in lists["removable"]], args.idle_days)
    sized = [r.size_bytes for r in lists["removable"] if r.size_bytes is not None]
    first: dict[str, int] = {}
    for row in lists["keep"]:
        first[row.keep[0]["code"]] = first.get(row.keep[0]["code"], 0) + 1
    doc = {"schema": WORKTREES_SCHEMA, "generated_at": iso(utcnow()), "idle_days": args.idle_days,
           "list_id": ident, "unread_repositories": unread,
           "servers": [{"repo": repo.name, "address": main.address, "branch": main.name, "commit": main.sha,
                        "error": main.error or None} for repo, main in look.mains.items()],
           "counts": {"worktrees": len(rows), "repositories": len({r.repo for r in rows}),
                      **{state: len(found) for state, found in lists.items()}, "keep_by_first_reason": first,
                      "removable_bytes": sum(sized), "removable_unsized": len(lists["removable"]) - len(sized)},
           "removable": [{**r.confirmed(), "size_bytes": r.size_bytes, "recreate": shlex.join(r.recreate())}
                         for r in lists["removable"]],
           **{state: [{"repo": r.repo, "path": r.path, "branch": r.branch, "head": r.head,
                       "reasons": r.keep + r.unknown} for r in lists[state]] for state in ("keep", "unknown")}}
    if args.output:
        atomic_write(args.output, json.dumps(doc, indent=2) + "\n")
    if args.json:
        print(json.dumps(doc, indent=2))
        return 0
    counts = doc["counts"]
    print(f"worktrees: {len(rows)} in {counts['repositories']} repositories: {counts['removable']} removable, "
          f"{counts['keep']} keep, {counts['unknown']} could not tell")
    for state, title in (("removable", "REMOVABLE"), ("keep", "KEEP"), ("unknown", "COULD NOT TELL")):
        if lists[state]:
            print(f"\n{title}")
        for row in lists[state]:
            path = os.path.relpath(row.path, args.root.parent) if Path(row.path).is_relative_to(args.root.parent) \
                else row.path
            if state == "removable":
                caches = sorted({d.rsplit("/", 1)[-1] for d in row.drops})
                why = (f"{row.branch or 'detached'} at {row.head[:10]}, "
                       f"{human(row.size_bytes) if row.size_bytes is not None else 'size unknown'}"
                       + (f", deletes caches: {', '.join(caches)}" if caches else ""))
            else:
                why = "; ".join(r["text"] for r in row.keep + row.unknown)
            print(printable(f"  {path}  {why}"))
    print("\nMAIN WAS READ FROM")
    for server in doc["servers"]:
        print(printable(f"  {server['repo']}  {server['address'] or 'no address'}  "
                        + (server["error"] or f"{server['branch']} at {server['commit'][:10]}")))
    for repo in unread:
        print(printable(f"  {repo['repo']}: its worktrees could not be listed ({repo['error']})"))
    if first:
        print("\nkeep by first reason: " + ", ".join(f"{k} {n}" for k, n in sorted(first.items(), key=lambda i: -i[1])))
    if sized:
        print(f"removing the {counts['removable']} would free up to {human(sum(sized))}"
              + (f" ({counts['removable_unsized']} not measured)" if counts["removable_unsized"] else "")
              + "; snapshots and shared files can hold some of it back")
    if lists["removable"]:
        print("nothing was removed. next: " + (
            f"agentops artifacts retire --worktrees {shlex.quote(str(args.output))} --apply --confirm {ident}"
            if args.output else "rerun with --output LIST to save this list for `retire --worktrees LIST`"))
    return 0


def cmd_retire_worktrees(args: argparse.Namespace) -> int:
    wt = worktree_checks()
    try:
        doc = json.loads(args.worktrees.read_text(encoding="utf-8"))
        if doc["schema"] != WORKTREES_SCHEMA:
            raise ValueError(f"not a {WORKTREES_SCHEMA} list")
        listed = [{k: row[k] for k in ("repo", "repo_path", "path", "head", "branch", "server", "drops",
                                         "drops_id")}
                  for row in doc["removable"]]
        idle_days = float(doc["idle_days"])
        ident = wt.list_id(listed, doc["idle_days"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Refused(f"{args.worktrees} is not a worktree list: {exc!r}") from exc
    if ident != doc.get("list_id"):
        raise Refused(f"{args.worktrees} was changed after the report wrote it; run the report again "
                      "(--repo narrows it)")
    if args.apply and args.confirm != ident:
        raise Refused(f"--apply needs --confirm {ident}, the id of this list of {len(listed)} worktree(s)"
                      if not args.confirm else f"--confirm {args.confirm} is not the id of this list")
    look = survey(args.root, idle_days)
    held = []
    for repo in look.repos if args.apply else []:  # one removing run per repository, whatever its --root
        if any(row["repo_path"] == str(repo) for row in listed):
            held.append(os.open(repo / ".git", os.O_RDONLY))
            try:
                fcntl.flock(held[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                for handle in held:
                    os.close(handle)
                raise Refused(f"another run is removing worktrees of {repo.name}; nothing was removed") from exc

    def record(row, action: str, error: str) -> None:
        path = Path(row.path)
        key = rel(args.root, path) if path.is_relative_to(args.root) else row.path
        again = shlex.join(row.recreate())
        answer = {"removing": f"removal started; if it is gone, recreate with: {again}",
                  "removed": f"worktree removed; recreate with: {again}",
                  "gone": f"{error}; recreate with: {again}",
                  "partly-removed": f"worktree partly removed: {error}; commit and branch are kept"
                  }.get(action, f"worktree not removed: {error}")
        append_path_map(args.root, {
            "schema": MAP_SCHEMA, "old_path": key, "class": "worktree", "action": action, "new_location": None,
            "retired_at": iso(utcnow()), "reason": args.reason, "repo": row.repo, "repo_path": row.repo_path,
            "path": row.path, "branch": row.branch, "commit": row.head, "deleted_caches": row.drops,
            "recreate": again, "answer": answer})

    results = []
    for entry in listed:
        try:
            if args.apply:
                result = look.remove(entry, record)
            else:
                row = look.recheck(entry)
                result = {"path": row.path, "result": "kept" if row.keep or row.unknown else "would-remove",
                          "reasons": row.keep + row.unknown}
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the others
            result = {"path": entry["path"], "result": "failed", "error": f"{type(exc).__name__}: {exc}"}
        results.append(result)
        if not args.json:
            why = result.get("error") or "; ".join(r["text"] for r in result.get("reasons") or [])
            print(printable(f"{result['result']}: {result['path']}" + (f" ({why})" if why else "")), flush=True)
    for handle in held:
        os.close(handle)
    if args.json:
        print(json.dumps({"dry_run": not args.apply, "list_id": ident, "results": results}, indent=2))
    elif not args.apply:
        print(f"dry run, nothing was removed. next: rerun with --apply --confirm {ident}")
    return 0 if all(r["result"] in ("removed", "would-remove") for r in results) else 1


def cmd_retire(args: argparse.Namespace) -> int:
    if bool(args.path) == bool(args.worktrees):
        raise ValueError("retire takes either a set path or --worktrees LIST")
    if args.worktrees:
        if args.archive_to or args.delete or args.replacement:
            raise ValueError("--archive-to, --delete and --replacement are for artifact sets, not --worktrees")
        return cmd_retire_worktrees(args)
    if args.confirm:
        raise ValueError("--confirm goes with --worktrees")
    root = args.root
    path, doc = managed(root, args.path)
    key = rel(root, path)
    dev_root = root.parent
    wts = worktrees_under(dev_root, path)
    if wts:
        raise Refused(f"{key} holds registered worktree(s) {', '.join(w['path'] for w in wts)}; "
                      "retire them with `git worktree remove` first, never mv or rm")
    failed: list[str] = []
    refs = summarize_citations([c for c in citations(dev_root, root, failed) if cites(key, c["target"])])
    cls = doc["class"]
    entry = {"schema": MAP_SCHEMA, "old_path": key, "class": cls, "owner": doc["owner"],
             "retired_at": iso(utcnow()), "reason": args.reason, "citations": refs}
    if cls == "release-input":
        hashes = file_hashes(path)
        held = hash_references(dev_root, root, sorted(set(hashes.values())), failed)
        entry["hashes"] = hashes
        if failed and args.delete and not args.archive_to:
            raise Refused(f"cannot tell whether {key} is still referenced: git grep failed in "
                          f"{', '.join(dict.fromkeys(failed))}; nothing was deleted")
        if held and not args.replacement:
            raise Refused(f"{key} is a release input whose hashes are still referenced in "
                          f"{', '.join(r['repo'] + ':' + r['file'] for r in held[:5])}; "
                          "name the replacement with --replacement PATH")
        # A citation by path only is as much a use as a hash: deleting would leave it dead.
        if refs and args.delete and not args.archive_to and not args.replacement:
            raise Refused(f"{key} is a release input still cited in "
                          f"{', '.join(r['repo'] + ':' + r['file'] for r in refs[:5])}; "
                          "keep it with --archive-to DIR, or name the replacement with --replacement PATH")
        if args.replacement:
            entry["replacement"] = args.replacement
    # Evidence is only ever archived: a citation the scan cannot see (another host, an
    # uncommitted note) must still resolve to the content, not to "deleted".
    if cls == "evidence" and args.delete:
        raise Refused(f"{key} is evidence: it is archived with --archive-to DIR, never deleted")
    if args.archive_to:
        entry.update(action="archived", new_location=str(archive_target(root, path, args.archive_to)))
    elif cls == "scratch" or (cls == "release-input" and args.delete):
        how = doc.get("regenerate") or f"cannot be regenerated: {doc.get('not_regenerable') or 'not stated'}"
        entry.update(action="deleted", new_location=None,
                     answer=f"deleted; regenerate with: {how}" if doc.get("regenerate") else f"deleted; {how}")
    else:
        raise Refused(f"{key} is {cls}: name --archive-to DIR (a durable home, e.g. inside a git "
                      "repository)" + (" or --delete" if cls == "release-input" else ""))
    if entry.get("action") == "archived":
        entry["answer"] = f"archived to {entry['new_location']}"
    if entry.get("replacement"):
        entry["answer"] += f"; replaced by {entry['replacement']}"
    if not args.apply:
        print(json.dumps({"dry_run": True, "path_map_entry": entry}, indent=2) if args.json else
              f"dry run: {key} ({cls}) would be {entry['action']}: {entry['answer']}\n"
              f"  citations: {sum(r['count'] for r in refs)} in {len(refs)} file(s); "
              f"the path map {root / PATH_MAP} gets the answer\n"
              f"next: rerun with --apply")
        return 0
    append_path_map(root, entry)
    try:
        if entry["action"] == "archived":
            target = Path(entry["new_location"])
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(path.resolve(), target)
            except OSError:
                try:
                    shutil.copytree(path, target, symlinks=True)
                except OSError:
                    shutil.rmtree(target, ignore_errors=True)  # no partial copy left behind
                    raise
                remove_tree(path)
            else:
                if path.is_symlink():
                    path.unlink()
            (target / CACHEDIR_TAG).unlink(missing_ok=True)
        else:
            remove_tree(path)
    except OSError as exc:
        append_path_map(root, {**entry, "action": "failed", "answer": f"retire failed: {exc}",
                               "retired_at": iso(utcnow())})
        raise Refused(f"retire of {key} failed: {exc}") from exc
    print(json.dumps(entry, indent=2) if args.json else f"{key}: {entry['answer']}")
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    root = args.root
    text = args.path
    marker = root.name + "/"
    entry = read_path_map(root).get(os.path.abspath(text))
    if entry and entry.get("class") == "worktree":  # a removed worktree outside the root
        live = Path(entry["old_path"]).exists()
        print(json.dumps({"path": entry["old_path"], "state": "live" if live else entry["action"],
                          "answer": entry["answer"], "retired": entry}, indent=2) if args.json
              else f"{entry['old_path']}: {'live' if live else entry['answer']}")
        return 0
    key = (os.path.normpath(text[text.index(marker):]) if marker in text
           else rel(root, resolve_set_path(root, text)))
    retired = read_path_map(root)
    hit = next((retired[old] for old in sorted(retired, key=len, reverse=True)
                if key == old or key.startswith(old + "/")), None)
    path = root.parent / key
    live = None
    for candidate in [path, *path.parents]:
        if candidate == root.parent or not candidate.is_relative_to(root):
            break
        if (candidate / MANIFEST).exists():
            doc, problems = read_manifest(candidate)
            live = {"set": rel(root, candidate), "class": (doc or {}).get("class"),
                    "owner": (doc or {}).get("owner"), "valid": not problems}
            break
    if path.exists():
        answer = {"path": key, "state": "live", "set": live}
    elif hit:
        answer = {"path": key, "state": hit.get("action"), "answer": hit.get("answer"),
                  "new_location": hit.get("new_location"), "retired": hit}
        if hit.get("new_location") and key != hit["old_path"]:
            answer["new_path"] = hit["new_location"] + key[len(hit["old_path"]):]
    else:
        answer = {"path": key, "state": "unknown"}
    if args.json:
        print(json.dumps(answer, indent=2))
    elif answer["state"] == "live":
        print(f"{key}: live" + (f" in {live['set']} ({live['class']}, {live['owner']['outcome']})"
                                if live and live["valid"] else " (unmanaged)"))
    elif answer["state"] == "unknown":
        print(f"{key}: missing, and the path map has no answer")
    else:
        print(f"{key}: {answer['answer']}" + (f" -> {answer['new_path']}" if answer.get("new_path") else ""))
    return 1 if answer["state"] == "unknown" else 0


# ------------------------------------------------------------------- CLI

class Parser(argparse.ArgumentParser):
    def error(self, message: str):  # usage errors exit 2 with a did-you-mean
        match = re.search(r"invalid choice: '([^']+)'", message)
        if match:
            close = difflib.get_close_matches(match.group(1), COMMANDS, n=1)
            if close:
                message += f"; did you mean '{close[0]}'?"
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def version() -> str:
    root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True)
    return f"agentops artifacts {SCHEMA} ({proc.stdout.strip() or 'unknown commit'})"


def build_parser() -> Parser:
    fmt = argparse.RawDescriptionHelpFormatter
    p = Parser(prog="agentops artifacts", description=__doc__, formatter_class=fmt)
    p.add_argument("--version", action="store_true", help="print the version and exit")
    p.add_argument("--root", type=Path, default=None,
                   help=f"the _artifacts directory (default $AGENTOPS_ARTIFACTS_DIR or {DEFAULT_ROOT})")
    sub = p.add_subparsers(dest="command", parser_class=Parser)
    common = argparse.ArgumentParser(add_help=False)  # --root also after the command word
    common.add_argument("--root", type=Path, default=argparse.SUPPRESS, help="the _artifacts directory")

    new = sub.add_parser("new", parents=[common], help="create an artifact set with its manifest", formatter_class=fmt,
                         description="Create _artifacts/<repo>/<set>/ with artifact-set.json.\n\nExamples:\n"
                         "  agentops artifacts new myrepo w12-frames --class scratch --outcome W-12 \\\n"
                         "      --regenerate 'make frames OUT=$DIR'\n"
                         "  agentops artifacts new agentops review-2026-12 --class evidence --outcome PR-560")
    new.add_argument("repo", help="owning repository name")
    new.add_argument("name", help="set name: the outcome or topic")
    new.add_argument("--class", dest="cls", choices=CLASSES, required=True)
    new.add_argument("--outcome", required=True, help="owning outcome, work item or topic id")
    new.add_argument("--session", default=os.environ.get("CLAUDE_SESSION_ID"),
                     help="owning session id (default $CLAUDE_SESSION_ID)")
    new.add_argument("--review-by", help="YYYY-MM-DD (default: today + 14/90/180 days by class)")
    new.add_argument("--days", type=int, help="review-by as days from today")
    new.add_argument("--regenerate", help="scratch: the command that regenerates the set")
    new.add_argument("--not-regenerable", metavar="REASON", help="scratch: why it cannot be regenerated")
    new.add_argument("--purpose", help="one line on what the set holds")
    new.add_argument("--local", action="store_true",
                     help="keep evidence or a release input in the root instead of the store")
    new.add_argument("--json", action="store_true")
    new.set_defaults(func=cmd_new)

    rep = sub.add_parser("report", parents=[common], help="read-only report of sets and unmanaged bulk", formatter_class=fmt,
                         description="List every set and unmanaged entry with size, exposure, worktrees and\n"
                         "citations. --check exits 1 when attention is due (the daily check).\n\nExamples:\n"
                         "  agentops artifacts report\n"
                         "  agentops artifacts report --check --legacy-before 2026-12-07 --output report.json")
    rep.add_argument("--json", action="store_true", help=f"emit {REPORT_SCHEMA}")
    rep.add_argument("--output", type=Path, help="also write the JSON report to this file")
    rep.add_argument("--check", action="store_true", help="exit 1 when the status is attention")
    rep.add_argument("--unmanaged-list-mib", type=float, default=100.0,
                     help="list unmanaged entries at least this large (default 100)")
    rep.add_argument("--unmanaged-attention-gib", type=float, default=10.0,
                     help="attention when unmanaged bytes total at least this (default 10)")
    rep.add_argument("--local-attention-gib", type=float, default=5.0,
                     help="evidence or release input this large outside the store needs attention")
    rep.add_argument("--cache-attention-gib", type=float, default=1.0,
                     help="this much rebuildable cache in evidence or a release input needs attention")
    rep.add_argument("--legacy-before", metavar="DATE",
                     help="rollout cutoff (YYYY-MM-DD or ISO time, UTC): unmanaged entries born and "
                     "worktrees registered before it are legacy, listed without attention")
    rep.add_argument("--no-exclusive", action="store_true", help="skip btrfs exclusive sizes")
    rep.add_argument("--no-citations", action="store_true", help="skip the git citation scan")
    rep.add_argument("--limit", type=int, default=25, help="unmanaged rows shown in text (0: all)")
    fin = rep.add_argument_group("worktrees", "Which worktrees of the repositories beside the root are finished. "
                                 "Reads the main branch from each server; removes nothing.")
    fin.add_argument("--worktrees", action="store_true", help=f"report worktrees instead ({WORKTREES_SCHEMA}); "
                     "goes with --json, --output and the options below")
    fin.add_argument("--repo", action="append", metavar="NAME", help="only this repository (repeatable)")
    fin.add_argument("--idle-days", type=float, default=7, help="keep what was used this recently (default 7)")
    fin.add_argument("--no-size", action="store_true", help="skip measuring what a removal frees")
    fin.add_argument("--size-seconds", type=float, default=300, help="stop measuring after this (default 300)")
    rep.set_defaults(func=cmd_report)

    red = sub.add_parser("redate", parents=[common], help="move a set's review-by date with a reason", formatter_class=fmt,
                         description="Examples:\n  agentops artifacts redate _artifacts/r/s --review-by "
                         "2027-01-15 --reason 'release slipped'")
    red.add_argument("path")
    red.add_argument("--review-by", required=True)
    red.add_argument("--reason", required=True)
    red.set_defaults(func=cmd_redate)

    mov = sub.add_parser("relocate", parents=[common], help="move a set in the root to the store (dry run by default)",
                         formatter_class=fmt, description=
                         "Copy evidence or a release input to the store, verify every file, and leave a link\n"
                         "at the old path, so citations still resolve. Refuses scratch and a set holding a\n"
                         "worktree.\n\nExamples:\n  agentops artifacts relocate _artifacts/r/review --apply")
    mov.add_argument("path")
    mov.add_argument("--apply", action="store_true", help="act; without it only the plan is printed")
    mov.set_defaults(func=cmd_relocate)

    ret = sub.add_parser("retire", parents=[common], help="delete scratch or archive evidence (dry run by default)",
                         formatter_class=fmt, description=
                         "Scratch is deleted. Evidence is archived with --archive-to, never deleted.\n"
                         "A release input is archived, or deleted with --delete. Refuses a set holding\n"
                         "a worktree, a path through a symlink, and a release input whose hashes any\n"
                         "checkout or worktree still references unless --replacement names its successor;\n"
                         "--delete also refuses one that is still cited by path.\n"
                         "--apply appends the answer for the old path to <root>/PATH-MAP.jsonl first.\n\n"
                         "Examples:\n"
                         "  agentops artifacts retire _artifacts/r/frames\n"
                         "  agentops artifacts retire _artifacts/r/review --archive-to /projects/archive --apply")
    ret.add_argument("path", nargs="?")
    ret.add_argument("--worktrees", metavar="LIST", type=Path, help="instead of a set: the removable worktrees of "
                     "a list written by `report --worktrees --output LIST`. Each is checked again right before "
                     "`git worktree remove` (never forced); branches stay, and the path map records how to "
                     "recreate it")
    ret.add_argument("--confirm", metavar="ID", help="with --worktrees --apply: the id the report printed for that list")
    ret.add_argument("--apply", action="store_true", help="act; without it only the plan is printed")
    ret.add_argument("--archive-to", metavar="DIR", help="durable directory to move the set into")
    ret.add_argument("--delete", action="store_true", help="delete a release input (evidence is "
                     "only archived)")
    ret.add_argument("--replacement", metavar="PATH", help="release input: what now carries the hash")
    ret.add_argument("--reason", default="outcome closed", help="recorded in the path map")
    ret.add_argument("--json", action="store_true")
    ret.set_defaults(func=cmd_retire)

    res = sub.add_parser("resolve", parents=[common], help="answer for a cited _artifacts path", formatter_class=fmt,
                         description="Examples:\n  agentops artifacts resolve _artifacts/r/frames/f1.png")
    res.add_argument("path")
    res.add_argument("--json", action="store_true")
    res.set_defaults(func=cmd_resolve)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(version())
        return 0
    if not args.command:
        parser.print_help()
        return 0
    args.root = Path(os.path.abspath(args.root or default_root()))
    try:
        return args.func(args)
    except Refused as exc:
        print(f"agentops artifacts: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:  # bad dates and similar input
        print(f"agentops artifacts: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
