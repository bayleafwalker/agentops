#!/usr/bin/env python3
"""Read-only supply-chain inventory and grant comparison for one skill directory.

`inventory` records a skill's source origin and revision, raw-byte digests of
every file, frontmatter metadata, declared path dependencies and source-side
load-path links. `compare` checks a prior grant envelope against a current
inventory and refuses inheritance when bytes, metadata, origin, dependencies or
coverage changed or cannot be verified.

Commands embedded in the skill body, referenced absolute paths and, for a skill
inside a plugin package, everything else in that package are recorded too.

Both commands are source-side observations. They never observe a live provider
load, never treat frontmatter as authority and never upgrade an inventory to a
qualification: unknown coverage stays unknown (W41-R4, AO-K04).
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

INVENTORY_SCHEMA = "agentops-skill-boundary-inventory/v2"
GRANT_SCHEMA = "agentops-skill-boundary-grant/v1"
COMPARISON_SCHEMA = "agentops-skill-boundary-comparison/v1"
OWNER_RECORD_SCHEMA = "agentops-skill-boundary-owner-record/v1"
INVENTORY_STATUS = "source-observed-not-qualified"
COMPARISON_STATUS = "source-comparison-not-qualified"

# Frontmatter keys that cannot carry execution authority on any known harness.
# Every other key, including unknown ones, is treated as permission-relevant:
# a change to it is handled as a possible widening (stricter reading).
INERT_FRONTMATTER_KEYS = frozenset({"name", "description", "license", "version", "argument-hint"})

# Native load paths from the #2488 coverage design. The inventory cannot observe
# any of them; each stays "unknown" until a native observation records a load.
NATIVE_LOAD_PATHS = ("skill-tool", "native-slash", "preloaded", "codex")

# Dependency classes this tool does not discover. Recorded as unknown, never as unused.
UNDISCOVERED_DEPENDENCY_CLASSES = (
    "executables-invoked-by-instructions",
    "transitive-imports-of-referenced-scripts",
    "environment-variables-and-credentials",
    "network-and-mcp-endpoints",
    # The reader of the skill text is a heuristic; a reference it misses leaves no entry.
    "unrecognised-references",
)

# References are any path-like word in the skill's Markdown. A word with a slash is a
# file reference if it holds a placeholder or glob, exists, has a file extension, starts
# with ./ or ../, begins with one of these directories, or is in code and begins with an
# existing directory.
_SOURCE_DIRS = frozenset({"scripts", "docs", "templates", "skills", "schemas", "config",
                          "_artifacts", "hooks", "bin"})
_WORD = re.compile(r"[^\s`\"'()\[\]|;=&\u201c\u201d\u2018\u2019\u00ab\u00bb\u2014\u2013\u2192\u2022\u3001]+")
_PLACEHOLDER_NAME = re.compile(r"<[A-Za-z][^<>\n`/]*>")
_CODE = re.compile(r"```.*?```|`[^`\n]+`", re.DOTALL)
_EXTENSION = re.compile(r"[^/]\.[A-Za-z][A-Za-z0-9]{0,9}$")
_LINK_REF = re.compile(r"\]\(([^)\s#]+)(?:#[^)]*)?\)")
_DYNAMIC = re.compile(r"[<>*{}$]")
_PLACEHOLDER = re.compile(r"[<>{}$]")
# Variables whose value is known from the source tree.
_VARIABLES = (("${CLAUDE_SKILL_DIR}/", "skill-relative"), ("$CLAUDE_SKILL_DIR/", "skill-relative"),
              ("${CLAUDE_PROJECT_DIR}/", "repository"), ("$CLAUDE_PROJECT_DIR/", "repository"))
# Claude Code runs these while it loads a skill: !`cmd` at a line start or after
# whitespace, and a fenced block opened with ```!.
_INLINE_COMMAND = re.compile(r"(?<!\S)!`([^`]+)`")
_FENCED_COMMAND = re.compile(r"^[ \t]*(`{3,})!(.*?)(?:^[ \t]*\1`*[ \t]*$|\Z)", re.MULTILINE | re.DOTALL)

# A plugin package adds nothing that can execute, connect or grant only if every file
# beside the skill is one of these, and the manifest has no other keys.
PLUGIN_MANIFESTS = (".claude-plugin/plugin.json", ".codex-plugin/plugin.json")
INERT_PACKAGE_FILES = frozenset({"README.md", "LICENSE"})
INERT_MANIFEST_KEYS = frozenset({"name", "version", "description", "author", "homepage",
                                 "repository", "license", "keywords"})
# A marketplace entry can set any plugin.json field; only these add nothing.
MARKETPLACE_FILE = ".claude-plugin/marketplace.json"
INERT_ENTRY_KEYS = INERT_MANIFEST_KEYS | {"source", "category", "tags", "displayName", "metadata"}
_FRONTMATTER_KEY = re.compile(r"^([A-Za-z0-9_-]+):(?:\s+(.*)|\s*)$")


class SkillBoundaryError(ValueError):
    """The skill tree or grant is unsafe or malformed; no report is produced."""


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise SkillBoundaryError(message)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


_VERIFIED = frozenset({"observed", "within-skill-tree", "observed-pattern"})


# --------------------------------------------------------------------------- source


# Git exports these to hooks and aliases. Inherited, they point every git call at the caller's
# repository, whatever directory it runs in (`git rev-parse --local-env-vars`).
_GIT_REPOSITORY_ENV = frozenset({
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES",
})


def git_environment() -> dict[str, str]:
    kept = {k: v for k, v in os.environ.items() if k not in _GIT_REPOSITORY_ENV}
    return {**kept, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}


def _git(repo_root: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True, text=True, check=False, timeout=20,
            env=git_environment(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _source(repo_root: Path, skill_rel: str, git: Any = None) -> dict[str, Any]:
    git = git or _git
    if git(repo_root, "rev-parse", "--is-inside-work-tree") != "true":
        return {"origin": "unknown", "revision": "unknown", "tree_state": "unknown",
                "repository_tree_state": "unknown", "vcs": "none-observed"}
    origin = git(repo_root, "config", "--get", "remote.origin.url") or "unknown"
    revision = git(repo_root, "rev-parse", "HEAD") or "unknown"
    skill_status = git(repo_root, "status", "--porcelain", "--untracked-files=all", "--", skill_rel)
    repo_status = git(repo_root, "status", "--porcelain", "--untracked-files=all")

    def state(value: str | None) -> str:
        return "unknown" if value is None else ("clean" if value == "" else "modified")

    return {"origin": origin, "revision": revision, "tree_state": state(skill_status),
            "repository_tree_state": state(repo_status), "vcs": "git"}


# --------------------------------------------------------------------------- files


def _files(skill_dir: Path, *, package: bool = False) -> list[dict[str, Any]]:
    """Every file under a skill. A package walk skips git data and records links."""
    entries: list[dict[str, Any]] = []
    for current, dirs, names in os.walk(skill_dir, topdown=True, followlinks=False):
        here = Path(current)
        if package:
            if here == skill_dir:
                dirs[:] = [d for d in dirs if d != ".git"]
                names = [n for n in names if n != ".git"]
            for name in [n for n in (*dirs, *names) if (here / n).is_symlink()]:
                entries.append({"path": (here / name).relative_to(skill_dir).as_posix(), "size": 0,
                                "sha256": _sha256(os.readlink(here / name).encode("utf-8", "surrogateescape")),
                                "executable": False, "symlink": True})
            dirs[:] = [d for d in dirs if not (here / d).is_symlink()]
            names = [n for n in names if not (here / n).is_symlink()]
        for name in list(dirs):
            _need(not (here / name).is_symlink(),
                  f"symlink refused inside skill tree: {(here / name).relative_to(skill_dir).as_posix()}")
        dirs.sort()
        for name in sorted(names):
            path = here / name
            rel = path.relative_to(skill_dir).as_posix()
            info = path.lstat()
            _need(not stat.S_ISLNK(info.st_mode), f"symlink refused inside skill tree: {rel}")
            _need(stat.S_ISREG(info.st_mode), f"non-regular file refused inside skill tree: {rel}")
            data = path.read_bytes()
            entries.append({
                "path": rel,
                "sha256": _sha256(data),
                "size": len(data),
                "executable": bool(info.st_mode & 0o111),
            })
    return sorted(entries, key=lambda e: e["path"])


def _tree_digest(files: list[dict[str, Any]]) -> str:
    lines = [f"{f['path']}\0{f['sha256']}\0{int(f['executable'])}" for f in files]
    return _sha256("\n".join(lines).encode("utf-8"))


# --------------------------------------------------------------------------- frontmatter


def _frontmatter(text: str) -> tuple[dict[str, Any], str, str]:
    """Return (frontmatter, status, body). Status is parsed | absent | unparsed."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, "absent", text
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return {}, "unparsed", text
    body = "\n".join(lines[end + 1:])
    parsed: dict[str, Any] = {}
    key: str | None = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _FRONTMATTER_KEY.match(line)
        if match:
            key = match.group(1)
            if key in parsed:
                return {}, "unparsed", body
            value = (match.group(2) or "").strip()
            parsed[key] = value if value not in {"", ">", "|", ">-", "|-"} else None
            continue
        stripped = line.strip()
        if key is None or not line[:1].isspace():
            return {}, "unparsed", body
        if stripped.startswith("- "):
            current = parsed[key]
            if current is None:
                parsed[key] = [stripped[2:].strip()]
            elif isinstance(current, list):
                current.append(stripped[2:].strip())
            else:
                return {}, "unparsed", body
        elif isinstance(parsed[key], list):
            return {}, "unparsed", body
        else:
            parsed[key] = f"{parsed[key]} {stripped}".strip() if parsed[key] else stripped
    return parsed, "parsed", body


# --------------------------------------------------------------------------- dependencies


def _outside(ref: str) -> bool:
    return ref.startswith(("/", "~", "$HOME/", "${HOME}/"))


def _exists(anchor: Path, ref: str, repo_root: Path) -> bool:
    path = Path(os.path.normpath(anchor / ref))
    return _inside(path, repo_root) and path != repo_root and os.path.lexists(path)


def _repository_suffix(ref: str, repo_root: Path) -> str | None:
    """The longest tail of an outside path that names a file in this repository."""
    parts = [p for p in ref.split("/") if p not in ("", ".", "..")]
    for start in range(len(parts)):
        tail = "/".join(parts[start:])
        if not _DYNAMIC.search(tail) and os.path.isfile(repo_root / tail):
            return tail
    return None


def _unprefixed(ref: str) -> tuple[str, str | None]:
    """A reference without a known variable, and the base that variable names."""
    for prefix, base in _VARIABLES:
        if ref.startswith(prefix):
            return ref.removeprefix(prefix), base
    return ref, None


def _punctuation(word: str) -> str:
    word = word.lstrip("@").split("#")[0].rstrip(".,;:!?\u2026\\")
    return re.sub(r"(:\d+)+$", "", word)


def _word(word: str) -> str:
    """A word without the punctuation and Markdown emphasis around it."""
    word = _punctuation(word)
    while len(word) > 2 and word[0] == word[-1] and word[0] in "*_~" and not word.startswith(("*/", "**/")):
        word = _punctuation(word[1:-1])
    if word.startswith("**") and not word.startswith("**/"):
        word = word.lstrip("*")
    if word.endswith("**") and not word.endswith("/**"):
        word = word.rstrip("*")
    if word.startswith("file://"):
        word = "/" + word.removeprefix("file://").lstrip("/")
    return word


def _words(raw: str, repo_root: Path, skill_dir: Path) -> list[str]:
    """The readings of one word: what it says, and any file inside stray punctuation."""
    def names_file(ref: str) -> bool:
        return not _outside(ref) and any(
            _exists(anchor, ref, repo_root) and os.path.isfile(anchor / ref) for anchor in (repo_root, skill_dir))

    word = _word(raw)
    inner = word[1:-1]
    if (word.startswith("<") and word.endswith(">") and not set("<>") & set(inner)
            and not inner.startswith("/") and "/" in inner.rstrip("/")):
        return [_word(inner) if names_file(_word(inner)) else word]
    words = [word]
    if "<" in word or ">" in word:  # redirections and markup, not <placeholder> names
        marked = _PLACEHOLDER_NAME.sub(lambda m: f"\x01{m[0][1:-1]}\x02", word)
        words = [_word(p.replace("\x01", "<").replace("\x02", ">")) for p in re.split(r"[<>]+", marked)]
    for item in list(words):
        core = _word(item.strip("*_~"))
        if core != item and names_file(core):
            if "*" not in item and not names_file(item):
                words.remove(item)  # stray emphasis, not another name
            words.append(core)
        pieces = [p for p in re.split(r"[:@?+]", item) if p != item]
        found = [p for p in pieces if names_file(p)]
        # Every path in it is a file, so the joined form names nothing further.
        if found and not _DYNAMIC.search(item) and found == [p for p in pieces if "/" in p] and item in words:
            words.remove(item)
        words += found
        outside = re.match(r"[A-Za-z][\w.+-]*:(?!//)((?:/|~/).+)", item)
        if outside:
            words.append(outside[1])
    return [w for w in words if w]


def _reference_base(word: str, in_code: bool, repo_root: Path, skill_dir: Path) -> list[str]:
    """Where a word in the skill text resolves from; empty when it is ordinary prose."""
    if "://" in word:
        return []
    variable = _unprefixed(word)[1]
    if variable:
        return [variable]
    unresolved = bool(_DYNAMIC.search(word))  # a placeholder or glob
    if unresolved and not re.search(r"[A-Za-z0-9]", word):
        return []
    if "/" not in word:
        if unresolved:
            is_glob = "*" in word and not _PLACEHOLDER.search(word)
            return ["repository"] if is_glob and (in_code or word.startswith("*.")) else []
        # .git is a file in a linked worktree; it is not something a skill ships or runs.
        return ["repository"] if word != ".git" and os.path.isfile(repo_root / word) else []
    segments = [p for p in word.split("/") if p]
    if _outside(word):
        if word.startswith("//") or not segments or word == "/dev/null":
            return []
        if word.startswith("/") and len(segments) < 2 and not unresolved and not _EXTENSION.search(word):
            return []  # a slash command such as /clear
        suffix = _repository_suffix(word, repo_root)
        return ["outside"] + (["repository-suffix"] if suffix else [])
    if not segments:
        return []
    anchors = (("repository", repo_root), ("skill-relative", skill_dir))
    if unresolved:
        if _PLACEHOLDER.search(word):
            return ["repository"]
        fixed = word.split("*")[0].rpartition("/")[0]
        return [base for base, anchor in anchors if fixed and os.path.isdir(anchor / fixed)] or ["repository"]
    found = [base for base, anchor in anchors if _exists(anchor, word, repo_root)]
    if found:
        return found
    head = segments[0]
    looks_like_file = bool(_EXTENSION.search(word)) or word.startswith(("./", "../"))
    in_known_dir = len(segments) > 1 and head in _SOURCE_DIRS
    in_code_dir = in_code and any(os.path.isdir(anchor / head) for anchor in (repo_root, skill_dir))
    return ["repository"] if looks_like_file or in_known_dir or in_code_dir else []


def _references(text: str, prefix: str, repo_root: Path, skill_dir: Path) -> set[tuple[str, str]]:
    """References in one Markdown file; `prefix` is its directory inside the skill."""
    refs: set[tuple[str, str]] = set()
    for match in _LINK_REF.finditer(text):
        target = _word(match.group(1).rstrip(".,;:'\"`"))
        if not target or "://" in target or target.startswith("mailto:"):
            continue
        variable = _unprefixed(target)[1]
        if _outside(target):
            refs.add((target, "outside"))
            if _repository_suffix(target, repo_root):
                refs.add((target, "repository-suffix"))
        elif variable:
            refs.add((target, variable))
        else:
            refs.add((os.path.normpath(os.path.join(prefix, target)) if prefix else target, "skill-relative"))
    text = _LINK_REF.sub("] ", text)
    for tag in set(re.findall(r"</([A-Za-z][\w-]*)>", text)):  # markup, not a placeholder
        text = re.sub(rf"</?{tag}(\s[^<>]*)?>", lambda m: f" {m[1] or ''} ", text)  # attributes may name files
    text = _PLACEHOLDER_NAME.sub(lambda m: m[0].replace(" ", "-"), text)

    def words(chunk: str) -> list[str]:
        return [word for raw in _WORD.findall(chunk) for part in ([raw] if "{" in raw else raw.split(","))
                for word in _words(part, repo_root, skill_dir)]

    code = {word for span in _CODE.findall(text) for word in words(span)}
    for word in words(text):
        refs.update((word, base) for base in _reference_base(word, word in code, repo_root, skill_dir))
    return refs


def _embedded_commands(text: str) -> list[str]:
    commands = {m.group(1).strip() for m in _INLINE_COMMAND.finditer(text)}
    commands |= {m.group(2).strip() for m in _FENCED_COMMAND.finditer(text)}
    return sorted(c for c in commands if c)


def _symlinked(path: Path, repo_root: Path) -> bool:
    probe = repo_root
    for part in path.relative_to(repo_root).parts:
        probe = probe / part
        if probe.is_symlink():
            return True
    return False


def _pattern(entry: dict[str, Any], pattern: str, anchor: Path, repo_root: Path,
             skill_dir: Path) -> dict[str, Any]:
    """Expand a glob and digest every match."""
    parts = pattern.split("/")
    first = next(i for i, part in enumerate(parts) if "*" in part)
    fixed = Path(os.path.normpath(anchor.joinpath(*parts[:first])))
    if not _inside(fixed, repo_root) or ".." in parts[first:]:
        entry["status"] = "refused-path-escape"
        return entry
    matches: list[dict[str, str]] = []
    found = glob.glob("/".join(parts[first:]), root_dir=fixed, recursive=True, include_hidden=True) \
        if fixed.is_dir() else []
    for name in sorted(found):
        path = Path(os.path.normpath(fixed / name))
        if ".git" in path.relative_to(repo_root).parts:
            continue
        if _symlinked(path, repo_root):
            entry["status"] = "refused-symlink"
            return entry
        if path.is_dir():
            if "**" in pattern:
                continue  # its files are matches of their own
            entry["status"] = "directory-not-digested"
            return entry
        matches.append({"path": path.relative_to(repo_root).as_posix(), "sha256": _sha256(path.read_bytes())})
    entry["matches"] = matches
    if not matches:
        entry["status"] = "pattern-without-match"
        return entry
    entry["sha256"] = _sha256(_canonical(matches))
    inside = all(_inside(repo_root / m["path"], skill_dir) for m in matches)
    entry["status"] = "within-skill-tree" if inside else "observed-pattern"
    return entry


def _dependency(ref: str, base: str, repo_root: Path, skill_dir: Path) -> dict[str, Any]:
    entry: dict[str, Any] = {"reference": ref, "resolved_from": base, "path": None,
                             "sha256": None, "status": "unknown"}
    if base == "outside":
        entry["status"] = "outside-repository"
        return entry
    target = ref
    if base == "repository-suffix":
        target = _repository_suffix(ref, repo_root) or ref
    target = _unprefixed(target)[0]
    anchor = skill_dir if base == "skill-relative" else repo_root
    if _PLACEHOLDER.search(target):
        entry["status"] = "dynamic"
        return entry
    if "*" in target:
        return _pattern(entry, target, anchor, repo_root, skill_dir)
    lexical = Path(os.path.normpath(anchor / target))
    if Path(target).is_absolute() or not _inside(lexical, repo_root):
        entry["status"] = "refused-path-escape"
        return entry
    entry["path"] = lexical.relative_to(repo_root).as_posix()
    if _symlinked(lexical, repo_root):
        entry["status"] = "refused-symlink"
    elif not lexical.exists():
        entry["status"] = "missing"
    elif lexical.is_dir():
        entry["status"] = "directory-not-digested"
    elif lexical.is_file():
        entry["sha256"] = _sha256(lexical.read_bytes())
        entry["status"] = "within-skill-tree" if _inside(lexical, skill_dir) else "observed"
    return entry


# --------------------------------------------------------------------------- package


def _package_root(skill_dir: Path, repo_root: Path) -> Path | None:
    """The nearest directory above the skill that carries a plugin manifest."""
    for parent in skill_dir.parents:
        if not _inside(parent, repo_root):
            break
        if any((parent / m).is_file() for m in PLUGIN_MANIFESTS):
            return parent
    return None


def _entry_directory(source: Any, root: Path, marketplace: dict[str, Any]) -> Path | None:
    """The local directory a marketplace entry names; None when it cannot be told."""
    if not isinstance(source, str) or not source or "\\" in source or ".." in source.split("/"):
        return None
    if source == "." or source.startswith("./"):
        return root / source
    metadata = marketplace.get("metadata")
    plugin_root = metadata.get("pluginRoot") if isinstance(metadata, dict) else None
    if ("/" in source or not isinstance(plugin_root, str) or plugin_root.startswith("/")
            or ".." in plugin_root.split("/")):
        return None
    return root / plugin_root / source


def _marketplaces(package: Path, repo_root: Path) -> tuple[list[dict[str, str]], list[str]]:
    """Entries at or above the package that name it or cannot be resolved, and what they add."""
    entries: list[dict[str, str]] = []
    additions: list[str] = []
    for root in (package, *package.parents):
        if not _inside(root, repo_root):
            break
        path = root / MARKETPLACE_FILE
        if not os.path.lexists(path):
            continue
        rel = path.relative_to(repo_root).as_posix()
        data = b""
        try:
            _need(not _symlinked(path, repo_root), "symlink")
            data = path.read_bytes()
            marketplace = json.loads(data)
            plugins = marketplace["plugins"]
            _need(isinstance(plugins, list) and all(isinstance(e, dict) for e in plugins), "plugins")
        except (OSError, ValueError, KeyError, TypeError):
            entries.append({"file": rel, "sha256": _sha256(data), "readable": False})
            additions.append(f"{rel}: not readable")
            continue
        for entry in plugins:
            directory = _entry_directory(entry.get("source"), root, marketplace)
            if directory is not None and directory.resolve() != package:
                continue
            entries.append({"file": rel, "sha256": _sha256(_canonical(entry))})
            if directory is None:
                additions.append(f"{rel}: source of {entry.get('name')} not resolved")
            else:
                additions += [f"{rel}:{key}" for key in sorted(set(entry) - INERT_ENTRY_KEYS)]
    return entries, additions


def _package(root: Path, repo_root: Path, skill_dir: Path) -> dict[str, Any]:
    """Every file of the package beside the skill, its marketplace entries, and what adds."""
    skill_prefix = skill_dir.relative_to(root).as_posix() + "/"
    files = [f for f in _files(root, package=True) if not f["path"].startswith(skill_prefix)]
    additions: list[str] = []
    for item in files:
        path = item["path"]
        if item.get("symlink"):
            item["resolves_to_skill"] = (root / path).resolve() == skill_dir
        if item["executable"] or item.get("symlink"):
            additions.append(path)
        elif path in PLUGIN_MANIFESTS:
            try:
                manifest = json.loads((root / path).read_bytes())
            except ValueError:
                manifest = None
            if isinstance(manifest, dict):
                additions += [f"{path}:{key}" for key in sorted(set(manifest) - INERT_MANIFEST_KEYS)]
            else:
                additions.append(path)
        elif path not in INERT_PACKAGE_FILES:
            additions.append(path)
    entries, from_marketplaces = _marketplaces(root, repo_root)
    return {"directory": root.relative_to(repo_root).as_posix(), "files": files,
            "marketplace_entries": entries, "additions": additions + from_marketplaces}


# --------------------------------------------------------------------------- load paths


def _load_path(link: str, repo_root: Path, skill_dir: Path, skill_tree_sha256: str | None = None) -> dict[str, Any]:
    path = Path(os.path.normpath(repo_root / link))
    entry: dict[str, Any] = {"path": link, "kind": "absent", "target": None,
                             "resolves_to_skill": False, "tree_sha256": None,
                             "observation": "source-link-only"}
    if not _inside(path, repo_root):
        entry["kind"] = "refused-path-escape"
        return entry
    if path.is_symlink():
        entry["kind"] = "symlink"
        entry["target"] = os.readlink(path)
        resolved = path.resolve()
        entry["resolves_to_skill"] = resolved == skill_dir
        if not entry["resolves_to_skill"] and resolved.is_dir() and _inside(resolved, repo_root):
            # Another directory with the same bytes loads the same skill.
            try:
                entry["resolves_to_skill"] = _tree_digest(_files(resolved)) == skill_tree_sha256
            except SkillBoundaryError:
                pass
        if not _inside(resolved, repo_root):
            entry["kind"] = "refused-symlink-escape"
            entry["resolves_to_skill"] = False
    elif path.is_dir():
        # A copy is loaded as its own bytes: it resolves to the skill only if its
        # digest equals the canonical tree. An unsafe copy is refused, not digested.
        entry["kind"] = "directory-copy"
        try:
            entry["tree_sha256"] = _tree_digest(_files(path))
        except SkillBoundaryError:
            entry["kind"] = "refused-unsafe-copy"
            return entry
        entry["resolves_to_skill"] = (path.resolve() == skill_dir
                                      or entry["tree_sha256"] == skill_tree_sha256)
    elif path.exists():
        entry["kind"] = "file"
    return entry


# --------------------------------------------------------------------------- inventory


def _provenance(record: dict[str, Any] | Path | None, name: str | None,
                trees: list[Path]) -> dict[str, Any]:
    """Publisher and trust class come only from a record the caller supplies."""
    if record is None:
        return {"publisher": "unknown", "trust_class": "unknown",
                "note": "not inferred from repository location; an owner record must supply it"}
    if isinstance(record, Path):
        _need(not any(_inside(record.resolve(), tree) for tree in trees),
              "owner record must not be part of the skill or its package")
        record = json.loads(record.read_text(encoding="utf-8"))
    fields = ("publisher", "trust_class", "recorded_by")
    _need(isinstance(record, dict) and record.get("schema_version") == OWNER_RECORD_SCHEMA
          and record.get("skill") == name
          and all(isinstance(record.get(k), str) and record[k].strip() for k in fields),
          f"owner record must be {OWNER_RECORD_SCHEMA} for skill {name} with {', '.join(fields)}")
    return {**{k: record[k] for k in fields}, "note": "supplied by an owner record; information only"}


def inventory(skill_dir: Path, *, repo_root: Path | None = None,
              load_paths: list[str] | None = None,
              owner_record: dict[str, Any] | Path | None = None, git: Any = None) -> dict[str, Any]:
    """Return a deterministic source-side inventory. Raises on unsafe trees.

    `git` replaces the function that runs git, so that a caller with many skills can cache it.
    """
    _need(not skill_dir.is_symlink(),
          "skill directory is a symlink; inventory the canonical source and pass the link as --load-path")
    skill_dir = skill_dir.resolve()
    _need(skill_dir.is_dir(), f"skill directory not found: {skill_dir}")
    if repo_root is None:
        top = _git(skill_dir, "rev-parse", "--show-toplevel")
        _need(top is not None, "repository root unknown; pass --repo-root")
        repo_root = Path(top)
    repo_root = repo_root.resolve()
    _need(_inside(skill_dir, repo_root) and skill_dir != repo_root,
          "skill directory escapes the repository root")
    skill_md = skill_dir / "SKILL.md"
    _need(skill_md.is_file() and not skill_md.is_symlink(), "SKILL.md is required as a regular file")

    files = _files(skill_dir)
    text = skill_md.read_bytes().decode("utf-8", errors="replace")
    frontmatter, fm_status, _ = _frontmatter(text)
    name = frontmatter.get("name") if isinstance(frontmatter.get("name"), str) else None
    permission_metadata = {k: v for k, v in sorted(frontmatter.items()) if k not in INERT_FRONTMATTER_KEYS}

    refs = _references(text, "", repo_root, skill_dir)
    for item in files:
        rel = item["path"]
        if rel != "SKILL.md" and rel.endswith(".md"):
            refs |= _references((skill_dir / rel).read_text(encoding="utf-8", errors="replace"),
                                os.path.dirname(rel), repo_root, skill_dir)
    dependencies = [_dependency(ref, base, repo_root, skill_dir) for ref, base in refs]
    dependencies.sort(key=lambda d: (d["reference"], d["resolved_from"]))

    links = set(load_paths or [])
    for prefix in (".claude/skills", ".agents/skills"):
        candidate = repo_root / prefix / skill_dir.name
        if candidate.is_symlink() or candidate.exists():
            links.add(f"{prefix}/{skill_dir.name}")
    load = [_load_path(link, repo_root, skill_dir, _tree_digest(files)) for link in sorted(links)]

    adapter_files = [f["path"] for f in files if f["path"].startswith("agents/")]
    skill_rel = skill_dir.relative_to(repo_root).as_posix()
    unresolved = sorted({d["status"] for d in dependencies} - _VERIFIED)
    package_root = _package_root(skill_dir, repo_root)
    package = None if package_root is None else _package(package_root, repo_root, skill_dir)
    return {
        "schema_version": INVENTORY_SCHEMA,
        "qualification_status": INVENTORY_STATUS,
        "skill": {"name": name or "unknown", "directory": skill_rel},
        "source": _source(repo_root, package["directory"] if package else skill_rel, git),
        "provenance": _provenance(owner_record, name, [skill_dir, *([package_root] if package_root else [])]),
        "files": files,
        "tree_sha256": _tree_digest(files),
        "frontmatter": {
            "status": fm_status,
            "values": frontmatter,
            "sha256": _sha256(_canonical(frontmatter)),
            "permission_metadata": permission_metadata,
            "permission_metadata_sha256": _sha256(_canonical(permission_metadata)),
            "authority": "none: metadata is recorded, never granted",
        },
        "adapter_files": adapter_files,
        "dependencies": dependencies,
        "embedded_commands": _embedded_commands(text),
        "package": package,
        "dependency_coverage": {
            "declared_path_references": "complete" if not unresolved else "incomplete",
            "unresolved_statuses": unresolved,
            "undiscovered_classes": {cls: "unknown" for cls in UNDISCOVERED_DEPENDENCY_CLASSES},
        },
        "load_paths": load,
        "provider_load_coverage": {path: "unknown" for path in NATIVE_LOAD_PATHS},
        "host_execution_policy": {
            "recorded": False,
            "note": "host execution policy and its revision live in the grant, not in distribution metadata",
        },
    }


# --------------------------------------------------------------------------- comparison


def _validate_inventory(report: Any, field: str) -> dict[str, Any]:
    _need(isinstance(report, dict), f"{field} must be an object")
    _need(report.get("schema_version") == INVENTORY_SCHEMA, f"{field} has unsupported schema_version")
    _need(report.get("qualification_status") == INVENTORY_STATUS,
          f"{field}.qualification_status must remain {INVENTORY_STATUS}")
    for key in ("skill", "source", "frontmatter", "dependency_coverage"):
        _need(isinstance(report.get(key), dict), f"{field}.{key} must be an object")
    for key in ("files", "dependencies", "load_paths", "embedded_commands"):
        _need(isinstance(report.get(key), list), f"{field}.{key} must be an array")
    package = report.get("package", False)
    _need(package is None or (isinstance(package, dict) and isinstance(package.get("directory"), str)
                              and isinstance(package.get("files"), list)
                              and isinstance(package.get("additions"), list)),
          f"{field}.package must be null or name its directory, files and additions")
    _need(isinstance(report.get("tree_sha256"), str), f"{field}.tree_sha256 must be a string")
    _need(_tree_digest(report["files"]) == report["tree_sha256"],
          f"{field}.tree_sha256 does not match its files")
    return report


def validate_grant(grant: Any) -> dict[str, Any]:
    _need(isinstance(grant, dict), "grant must be an object")
    _need(grant.get("schema_version") == GRANT_SCHEMA, "grant has unsupported schema_version")
    for key in ("host_policy_ref", "host_policy_revision", "granted_by"):
        _need(isinstance(grant.get(key), str) and bool(grant[key].strip()), f"grant.{key} must be a non-empty string")
    accepted = grant.get("accepted_dynamic_references", [])
    _need(isinstance(accepted, list) and all(isinstance(r, str) and _DYNAMIC.search(r) for r in accepted),
          "grant.accepted_dynamic_references must list dynamic reference strings")

    def strings(key: str) -> list[str]:
        value = grant.get(key, [])
        _need(isinstance(value, list) and all(isinstance(v, str) for v in value),
              f"grant.{key} must list strings")
        return value

    _need(all(_outside(r) for r in strings("accepted_outside_references")),
          "grant.accepted_outside_references must list absolute or home paths")
    strings("accepted_commands")
    _need(set(strings("accepted_unknown_classes")) <= set(UNDISCOVERED_DEPENDENCY_CLASSES),
          "grant.accepted_unknown_classes must name known dependency classes")
    _need(isinstance(grant.get("package_directory", ""), str), "grant.package_directory must be a string")
    baseline = _validate_inventory(grant.get("inventory"), "grant.inventory")
    # A grant may only approve bytes a revision attests: an unknown origin or revision,
    # or uncommitted skill bytes, cannot be the baseline that later inventories inherit.
    source = baseline["source"]
    _need(source.get("origin") not in (None, "unknown"), "grant.inventory.source.origin must be known")
    _need(source.get("revision") not in (None, "unknown"), "grant.inventory.source.revision must be known")
    _need(source.get("tree_state") == "clean", "grant.inventory.source.tree_state must be clean")
    return grant


def compare(grant: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Decide whether `current` may inherit `grant`. Any doubt denies inheritance."""
    validate_grant(grant)
    _validate_inventory(current, "current")
    prior = grant["inventory"]
    reasons: list[dict[str, str]] = []

    def deny(code: str, detail: str) -> None:
        reasons.append({"code": code, "detail": detail})

    if prior["skill"].get("name") != current["skill"].get("name") or prior["skill"].get("name") == "unknown":
        deny("skill-identity", f"{prior['skill'].get('name')} -> {current['skill'].get('name')}")
    package, prior_package = current["package"], prior["package"]
    relocated = prior["skill"].get("directory") != current["skill"].get("directory")
    # Native packaging replaces the adapter: only into the package the grant names.
    repackaged = (relocated and prior_package is None and package is not None
                  and package.get("directory") == grant.get("package_directory"))
    if repackaged:
        for addition in package["additions"]:
            deny("package-adds-content", addition)
    elif package != prior_package:
        deny("package-changed", str((package or prior_package).get("directory")))
    if relocated and not repackaged:
        deny("skill-directory-changed", f"{prior['skill'].get('directory')} -> {current['skill'].get('directory')}")

    src = current["source"]
    if src.get("origin") == "unknown":
        deny("origin-unknown", "current source origin is unknown")
    elif src.get("origin") != prior["source"].get("origin"):
        deny("origin-changed", f"{prior['source'].get('origin')} -> {src.get('origin')}")
    if src.get("revision") == "unknown":
        deny("revision-unknown", "current source revision is unknown")
    if src.get("tree_state") != "clean":
        deny("tree-not-clean", f"skill tree state is {src.get('tree_state')}; bytes are not attested by a revision")

    for item in (package or {}).get("files", []):
        # Only the link text is recorded, so what it points at could change unseen.
        if item.get("symlink") and not item.get("resolves_to_skill"):
            deny("package-link-not-resolving-to-skill", item["path"])
    for item in (package or {}).get("marketplace_entries", []):
        if item.get("readable") is False:  # a link to one, or no valid marketplace: its entries are unknown
            deny("marketplace-not-readable", item["file"])

    prior_files = {f["path"]: f for f in prior["files"]}
    current_files = {f["path"]: f for f in current["files"]}
    for path in sorted(prior_files.keys() | current_files.keys()):
        before, after = prior_files.get(path), current_files.get(path)
        if before is None:
            deny("file-added", path)
        elif after is None:
            deny("file-removed", path)
        elif before["sha256"] != after["sha256"]:
            deny("file-bytes-changed", path)
        elif before.get("executable") != after.get("executable"):
            deny("file-mode-changed", path)
    if prior["tree_sha256"] != current["tree_sha256"] and not any(
            r["code"].startswith("file-") for r in reasons):
        deny("tree-digest-mismatch", f"{prior['tree_sha256']} -> {current['tree_sha256']}")

    fm_prior, fm_now = prior["frontmatter"], current["frontmatter"]
    if fm_now.get("status") != "parsed":
        deny("frontmatter-unverified", f"frontmatter status is {fm_now.get('status')}")
    prior_perm = fm_prior.get("permission_metadata") or {}
    now_perm = fm_now.get("permission_metadata") or {}
    for key in sorted(prior_perm.keys() | now_perm.keys()):
        if key not in prior_perm:
            deny("permission-metadata-added", key)
        elif key not in now_perm:
            deny("permission-metadata-removed", key)
        elif prior_perm[key] != now_perm[key]:
            deny("permission-metadata-changed", key)

    external = sorted({d["reference"] for d in current["dependencies"]
                       if d["status"] in {"observed", "observed-pattern"}})
    if external and src.get("revision") != prior["source"].get("revision"):
        # Referenced scripts may import or invoke files this tool does not digest; that
        # transitive closure is unknown, so a new revision cannot carry the grant over.
        deny("revision-changed-with-external-dependencies", ", ".join(external))
    if external and src.get("repository_tree_state") != "clean":
        deny("repository-not-clean-with-external-dependencies",
             f"repository tree state is {src.get('repository_tree_state')}")

    prior_links = {entry["path"]: entry for entry in prior["load_paths"]}
    current_links = {entry["path"]: entry for entry in current["load_paths"]}
    for link in sorted(prior_links.keys() | current_links.keys()):
        before, after = prior_links.get(link), current_links.get(link)
        if repackaged:
            # The old links may go; whatever still loads must be the same bytes.
            if after is not None and after.get("kind") != "absent" and not after.get("resolves_to_skill"):
                deny("load-path-not-resolving-to-skill", f"{link} ({after.get('kind')})")
            continue
        if after is None or after.get("kind") == "absent":
            deny("load-path-removed", link)
            continue
        if not after.get("resolves_to_skill"):
            deny("load-path-not-resolving-to-skill", f"{link} ({after.get('kind')})")
        if before is None:
            deny("load-path-added", link)
        elif any(before.get(k) != after.get(k) for k in ("kind", "target", "tree_sha256")):
            deny("load-path-changed", link)

    prior_deps = {(d["reference"], d["resolved_from"]): d for d in prior["dependencies"]}
    accepted_dynamic = set(grant.get("accepted_dynamic_references", []))
    # Dependencies the grant owner, not metadata, accepted without any verification.
    acceptable = {"dynamic": accepted_dynamic, "pattern-without-match": accepted_dynamic,
                  "outside-repository": set(grant.get("accepted_outside_references", []))}
    unverified: dict[str, str] = {}
    for dep in current["dependencies"]:
        key = (dep["reference"], dep["resolved_from"])
        before, status = prior_deps.get(key), dep["status"]
        if before and before.get("status") == status and dep["reference"] in acceptable.get(status, ()):
            unverified[dep["reference"]] = status
        elif before and before.get("status") == "observed-pattern" and status == "pattern-without-match":
            deny("dependency-bytes-changed", dep["reference"])
        elif status not in _VERIFIED:
            deny(f"dependency-{status}", dep["reference"])
        elif before is None:
            deny("dependency-added", dep["reference"])
        elif before.get("sha256") != dep["sha256"] or before.get("status") != status:
            deny("dependency-bytes-changed", dep["reference"])
    for key in sorted(prior_deps.keys() - {(d["reference"], d["resolved_from"]) for d in current["dependencies"]}):
        deny("dependency-reference-removed", key[0])

    accepted_commands = set(grant.get("accepted_commands", []))
    for command in current["embedded_commands"]:
        if command not in accepted_commands:
            deny("embedded-command", command)

    accepted_classes = set(grant.get("accepted_unknown_classes", []))
    classes = set(UNDISCOVERED_DEPENDENCY_CLASSES) | set(
        current["dependency_coverage"].get("undiscovered_classes") or {})
    for cls in sorted(classes - accepted_classes):
        deny("unknown-class-not-accepted", cls)

    reasons.sort(key=lambda r: (r["code"], r["detail"]))
    inherit = not reasons
    return {
        "schema_version": COMPARISON_SCHEMA,
        "qualification_status": COMPARISON_STATUS,
        "skill": current["skill"].get("name"),
        "inherit": inherit,
        "inherited_host_policy_ref": grant["host_policy_ref"] if inherit else None,
        "inherited_host_policy_revision": grant["host_policy_revision"] if inherit else None,
        "reasons": reasons,
        "authority_source": "grant host policy only; frontmatter and adapter metadata never grant authority",
        "provider_load_coverage": {path: "unknown" for path in NATIVE_LOAD_PATHS},
        "provenance": current.get("provenance"),
        "accepted_unverified_references": [{"reference": r, "status": unverified[r]} for r in sorted(unverified)],
        "accepted_commands": sorted(accepted_commands & set(current["embedded_commands"])),
        "accepted_unknown_dependency_classes": {cls: "unknown" for cls in sorted(accepted_classes & classes)},
        "undiscovered_dependency_classes": {cls: "unknown" for cls in UNDISCOVERED_DEPENDENCY_CLASSES},
    }


# --------------------------------------------------------------------------- CLI


def _dump(payload: Any) -> str:
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    inv = sub.add_parser("inventory", help="print a source-side inventory of one skill directory")
    inv.add_argument("skill_dir", type=Path)
    inv.add_argument("--repo-root", type=Path)
    inv.add_argument("--load-path", action="append", default=[],
                     help="repository-relative link or copy the harness may load from (repeatable)")
    inv.add_argument("--owner-record", type=Path, help=f"{OWNER_RECORD_SCHEMA} from the skill's owner")
    cmp_ = sub.add_parser("compare", help="decide whether a current inventory may inherit a prior grant")
    cmp_.add_argument("--grant", type=Path, required=True, help=f"{GRANT_SCHEMA} envelope")
    group = cmp_.add_mutually_exclusive_group(required=True)
    group.add_argument("--current", type=Path, help="current inventory JSON")
    group.add_argument("--skill-dir", type=Path, help="inventory this directory now")
    cmp_.add_argument("--repo-root", type=Path)
    cmp_.add_argument("--load-path", action="append", default=[])
    cmp_.add_argument("--owner-record", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "inventory":
            sys.stdout.write(_dump(inventory(args.skill_dir, repo_root=args.repo_root,
                                             load_paths=args.load_path, owner_record=args.owner_record)))
            return 0
        grant = json.loads(args.grant.read_text(encoding="utf-8"))
        if args.current is not None:
            current = json.loads(args.current.read_text(encoding="utf-8"))
        else:
            current = inventory(args.skill_dir, repo_root=args.repo_root, load_paths=args.load_path,
                                owner_record=args.owner_record)
        result = compare(grant, current)
    except (OSError, json.JSONDecodeError, SkillBoundaryError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    sys.stdout.write(_dump(result))
    return 0 if result["inherit"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
