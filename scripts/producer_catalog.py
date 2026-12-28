#!/usr/bin/env python3
"""Catalog which declared contracts anything has ever produced: `agentops producer-catalog`.

A contract here is a schema or a validated vocabulary. The recurring defect is one that
is declared, tested, and never exercised by any writer. ``build`` reads the sources once
into a SQLite catalog; ``query`` answers from the catalog alone, without touching them::

    agentops producer-catalog build [--workspace DIR] [--root DIR ...]
    agentops producer-catalog query [--json] [--fail-on no-instance,examples-only]

This is an instrument, not a gate: ``query`` exits 0 whatever it finds unless
``--fail-on`` names a state (then 1). Exit 2 is a usage error, a failed build, a catalog
that is missing, incomplete or from another format version, or any unexpected error.
A source that becomes unreadable turns ``no-instance`` and ``examples-only`` into
``cannot-determine``, so ``--fail-on no-instance,examples-only`` can then go from 1 to 0:
a caller relying on it must also check the unreadable counts. The catalog holds private
paths, so it lives outside the repository (mode 0600) and must never be committed.

Contracts are derived, never listed by hand:

* every ``*.schema.json`` under ``DEFAULT_CONTRACT_DIRS`` and under any other top-level
  directory that holds one;
* every module-level ``UPPER_CASE`` string collection in ``auditctl/validation.py``,
  read with ``ast`` and never imported. Their tokens are looked for in events only,
  that is in audit stores and shards, not in other JSON files.

An instance of a schema is recognised by its ``schema_version`` token (``const`` or a
string ``enum``), by a ``$schema`` equal to its ``$id``, or by shape, which only a
closed schema with two or more required properties that ``schema_check`` can fully
enforce may claim. ``$id`` alone does not make a contract determinable: it names the
schema, and a producer need not write it. A vocabulary token is observed as a value,
a key or (for ``wi:``-like tokens) a value prefix anywhere in an event.

Instances are looked for in every ``.auditctl/auditctl.db`` under the workspace's parent
and the search roots, every ``_artifacts/*/audit*/*.ndjson`` shard and every other JSON
file under the roots. The roots are the workspace, the materialized project folders in
``../_projects``, and any ``--root``.

States: ``produced`` (an instance in an audit store, shard, ``_artifacts/`` or
``evidence/``), ``examples-only`` (only committed or example files, which is not a
pass), ``no-instance``, and ``cannot-determine``: a probe that cannot run is not a
negative result. That is:

* a schema that does not parse or offers no discriminator;
* the whole vocabulary family, as one finding, when ``validation.py`` is missing, does
  not parse or has no recognised constant;
* a schema without a producing instance when any store, shard or JSON file could not be
  read; a vocabulary without an observed token when a store or shard could not be read.

``produced`` stands, because one instance is enough, but a vocabulary's unobserved
tokens are then only "not seen in what was read". Unreadable sources are listed as probe
errors. A store with no ``audit_event`` table was read and holds no events, so it is
listed apart. Text that is not JSON, or exceeds what the parser accepts, is counted as
unparsed and changes no state. A shard that is not UTF-8 is unreadable (a producer's
whole log is lost); a JSON file that is not UTF-8 is unparsed, like any non-JSON file.

``produced`` does not mean the instance came from real work: a test row in a live store
counts. So findings carry their loci and the spread of their events (sources, days,
subjects), and the reader judges.
"""
from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import traceback
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent

#: Bump when the tables or their meaning change; ``query`` refuses any other value.
FORMAT_VERSION = 3

#: The four reported states, in the order a reader should scan them: worst first,
#: with the honest non-answer last so it is never mistaken for a verdict.
STATES = ("no-instance", "examples-only", "produced", "cannot-determine")

#: Where a matched instance was found. The first two are production, the last two
#: are not, and keeping them apart is the whole point of ``examples-only``.
LOCUS_TIERS = ("runtime", "artifact", "example", "committed")
PRODUCING_TIERS = frozenset({"runtime", "artifact"})

#: Directories that hold build output, caches or vendored code. Nothing under them
#: is evidence that a contract was produced by this workspace.
SKIP_DIRS = frozenset({
    ".git", "node_modules", ".next", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".venv", "venv", "dist", "build", ".ruff_cache", ".worktrees",
})

#: Path segments that mark a JSON file as illustrative rather than produced.
EXAMPLE_SEGMENTS = frozenset({"tests", "test", "fixtures", "fixture", "examples", "testdata"})

#: Roots under which a JSON file is evidence that a tool ran, not that an author typed.
ARTIFACT_SEGMENTS = ("_artifacts", "evidence")

#: A schema with no self-identifying token is only usable as a discriminator when
#: it is tight enough that matching it means something. Two required properties is
#: the floor: a single-required-property closed object still matches too much.
MIN_REQUIRED_FOR_STRUCTURAL = 2

#: Top-level directories always scanned for schema contracts, whether or not they
#: currently hold one. Named explicitly so an empty one still reports as scanned
#: rather than silently vanishing from the count.
DEFAULT_CONTRACT_DIRS = ("schemas", "model", "session-mechanization", "environment-record")


#: What ``json`` raises on text it will not take: a syntax or encoding error and an
#: over-long integer are ValueErrors, deep nesting is a RecursionError.
_UNPARSABLE = (ValueError, RecursionError)

#: No event-type vocabulary exists to derive contracts from, so the census is the
#: inverse measurement: not "which declared type has no producer" but "which producer
#: has no declared type".
NO_DECLARED_EVENT_TYPE_VOCABULARY = (
    "auditctl declares no event-type vocabulary: validate_event_object accepts any "
    "non-empty type string, and validate_dispatch_exit_metadata branches on one "
    "literal rather than enumerating a set. Every type below is therefore a producer "
    "with no contract -- the mirror of the defect this check was built for."
)

_TABLES = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE contract (id INTEGER PRIMARY KEY, name TEXT, family TEXT, source TEXT,
                       discriminators TEXT, undetermined TEXT, members TEXT, aliases TEXT);
CREATE TABLE instance (contract INTEGER, locus TEXT, tier TEXT, via TEXT, count INTEGER);
CREATE INDEX instance_contract ON instance (contract);
-- Events grouped by what their spread is made of. contract 0 is the event-type census.
CREATE TABLE event (contract INTEGER, type TEXT, source TEXT, actor TEXT, day TEXT,
                    subject TEXT, count INTEGER);
CREATE INDEX event_contract ON event (contract, type);
"""


def _load_schema_check():
    """Import the sibling hand-rolled validator by path, not by package name.

    These scripts are not a package and are run from anywhere, so a plain import
    would resolve against the caller's CWD.
    """
    spec = importlib.util.spec_from_file_location(
        "_producer_catalog_schema_check", HERE / "schema_check.py"
    )
    if spec is None or spec.loader is None:  # pragma: no cover - packaging accident
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
# Contract discovery
# --------------------------------------------------------------------------- #


@dataclass
class Contract:
    """A declared contract and the discriminators by which its instances are known."""

    contract_id: str
    family: str                  # "schema" | "vocabulary"
    source: Path
    token: tuple = ()            # accepted schema_version values
    token_required: bool = False
    schema_id: str | None = None  # $id
    schema: dict | None = None
    structural: bool = False
    undetermined: str | None = None
    members: tuple = ()          # vocabulary tokens
    aliases: tuple = ()

    @property
    def discriminators(self):
        if self.family == "vocabulary":
            return ["token-occurrence"]
        found = (("schema_version", self.token), ("$id", self.schema_id),
                 ("structural", self.structural))
        return [name for name, usable in found if usable]


def discover_contract_roots(workspace):
    """``DEFAULT_CONTRACT_DIRS``, present or not, plus any top-level directory with a schema."""
    roots = [workspace / name for name in DEFAULT_CONTRACT_DIRS]
    seen_names = set(DEFAULT_CONTRACT_DIRS)
    try:
        entries = sorted(workspace.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if not entry.is_dir() or entry.name in seen_names or entry.name in SKIP_DIRS:
            continue
        if entry.name.startswith("."):
            continue
        try:
            hit = next(entry.rglob("*.schema.json"), None)
        except OSError:
            hit = None
        if hit is not None:
            roots.append(entry)
            seen_names.add(entry.name)
    return roots


def discover_schema_contracts(roots, checker):
    """Every ``*.schema.json`` under any of ``roots``, with its discriminators.

    A schema that will not parse, or that offers no usable discriminator, is
    returned carrying an ``undetermined`` reason rather than dropped. Dropping it
    would report the workspace as cleaner than it is.
    """
    contracts = []
    seen_paths = set()
    found = []
    for root in roots:
        if not root.is_dir():
            continue
        # Follow symlinks: a contract reachable from more than one top-level
        # directory (``session-mechanization/session-binding.schema.json`` links
        # to ``schemas/session-binding.schema.json``) is discovered once here and
        # deduplicated below rather than counted as two contracts.
        try:
            root_found = root.rglob("*.schema.json", recurse_symlinks=True)
        except TypeError:  # Python < 3.13
            import glob
            root_found = (Path(p) for p in glob.glob(str(root / "**" / "*.schema.json"), recursive=True))
        found.extend(root_found)
    for path in sorted(found):
        if _skipped(path):
            continue
        resolved = path.resolve()
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        contract_id = path.stem.removesuffix(".schema").removesuffix(".v1").removesuffix(".v2")
        try:
            schema = json.loads(path.read_text(encoding="utf-8"))
        except _UNPARSABLE as exc:
            contracts.append(Contract(
                contract_id, "schema", path,
                undetermined=f"schema does not parse: {exc}",
            ))
            continue
        if not isinstance(schema, dict):
            contracts.append(Contract(
                contract_id, "schema", path,
                undetermined="schema is not a JSON object",
            ))
            continue

        tokens = _identity_tokens(schema)
        required = schema.get("required")
        token_required = bool(tokens) and isinstance(required, list) and "schema_version" in required
        schema_id = schema.get("$id") if isinstance(schema.get("$id"), str) else None

        structural, reason = _structural_usable(schema, checker)
        undetermined = None
        if not (tokens or structural):
            # ``$id`` deliberately does not count: see the module docstring.
            undetermined = f"no derivable discriminator ({reason})"
        contracts.append(Contract(
            contract_id, "schema", path,
            token=tokens, token_required=token_required, schema_id=schema_id,
            schema=schema, structural=structural, undetermined=undetermined,
        ))
    return contracts


def _identity_tokens(schema):
    """The ``schema_version`` values that name this contract, as a tuple.

    A string ``enum`` is one contract with several names. An integer ``enum``
    (``{"enum": [1, 2]}``) counts revisions and identifies nothing, so it is refused.
    """
    version = (schema.get("properties") or {}).get("schema_version")
    if not isinstance(version, dict):
        return ()
    if isinstance(version.get("const"), str):
        return (version["const"],)
    enum = version.get("enum")
    if isinstance(enum, list) and enum and all(isinstance(v, str) for v in enum):
        return tuple(enum)
    return ()


def _structural_usable(schema, checker):
    """Can this schema be used as a discriminator on shape alone?

    Only when it is closed and demands at least two properties, *and* the sibling
    checker will actually enforce it. A keyword the checker refuses is not a
    weaker match, it is an unexamined one.
    """
    if checker is None:
        return False, "schema_check unavailable"
    if schema.get("additionalProperties") is not False:
        return False, "schema is open (additionalProperties is not false)"
    required = schema.get("required")
    if not isinstance(required, list) or len(required) < MIN_REQUIRED_FOR_STRUCTURAL:
        return False, f"fewer than {MIN_REQUIRED_FOR_STRUCTURAL} required properties"
    try:
        checker.validate({}, schema)
    except checker.UnsupportedKeyword as exc:
        return False, f"schema_check cannot enforce: {exc}"
    except Exception as exc:  # pragma: no cover - defensive
        return False, f"schema_check raised {type(exc).__name__}: {exc}"
    return True, "closed and discriminating"


def discover_vocabulary_contracts(validation_source):
    """Every literal string-collection constant in ``auditctl/validation.py``.

    Returns ``(contracts, error)``; ``contracts`` is None when the source could not be
    read, and empty, with an error, when it holds no recognised constant. An alias
    (``X = Y``) is a note on ``Y``, not a second contract.
    """
    try:
        text = validation_source.read_text(encoding="utf-8")
        tree = ast.parse(text)
    except (OSError, SyntaxError, ValueError, RecursionError) as exc:
        return None, f"cannot read {validation_source}: {exc}"

    vocabularies = {}
    aliases = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or not target.id.isupper():
            continue
        members = _string_collection(node.value)
        if members is not None:
            vocabularies[target.id] = members
        elif isinstance(node.value, ast.Name) and node.value.id.isupper():
            aliases.setdefault(node.value.id, []).append(target.id)

    contracts = []
    for name in sorted(vocabularies):
        contracts.append(Contract(
            name, "vocabulary", validation_source, members=vocabularies[name],
            aliases=tuple(aliases.get(name, ())),
        ))
    if not contracts:
        return contracts, f"no recognised vocabulary constant in {validation_source}"
    return contracts, None


def _string_collection(node):
    """The string members of a literal set/tuple/list, or a dict's literal keys."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "frozenset":
        if len(node.args) == 1:
            return _string_collection(node.args[0])
        return None
    if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
        values = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        if values and len(values) == len(node.elts):
            return tuple(values)
        return None
    if isinstance(node, ast.Dict):
        keys = [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        if keys and len(keys) == len(node.keys):
            return tuple(keys)
        return None
    return None


def find_auditctl_validation(search_from):
    """Locate ``auditctl/validation.py`` among the workspace's sibling repositories.

    Derived, like everything else: the parent tree is scanned one level deep for a
    repository that contains it. Absence is reported, never assumed away.
    """
    candidates = [search_from / "auditctl" / "validation.py"]
    parent = search_from.parent
    if parent != search_from:
        for entry in sorted(parent.iterdir()) if parent.is_dir() else []:
            if entry.is_dir() and not entry.name.startswith("."):
                candidates.append(entry / "auditctl" / "validation.py")
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


# --------------------------------------------------------------------------- #
# Sources
# --------------------------------------------------------------------------- #


def _skipped(path):
    return any(part in SKIP_DIRS for part in path.parts)


def locus_tier(path):
    """Classify where a JSON file sits. See ``LOCUS_TIERS``.

    ``committed`` (a record beside its own schema) counts as an example that did not
    say so.
    """
    parts = path.parts
    name = path.name
    if name.endswith(".example.json") or "example" in name:
        return "example"
    if any(part in EXAMPLE_SEGMENTS for part in parts):
        return "example"
    if any(part in ARTIFACT_SEGMENTS or part.startswith("_artifacts") for part in parts):
        return "artifact"
    return "committed"


def collect_json_files(roots):
    """Every candidate JSON document under the roots, excluding the schemas themselves."""
    seen = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.json")):
            if _skipped(path) or path.name.endswith(".schema.json"):
                continue
            resolved = path.resolve()
            # os.path.isdir, not path.is_dir(): before Python 3.14 that raises in a
            # directory that cannot be searched; the read below reports it instead.
            if resolved in seen or os.path.isdir(path):  # a directory can be named *.json
                continue
            seen.add(resolved)
            yield path


def collect_audit_stores(roots):
    """Every ``.auditctl/auditctl.db`` under the roots. Enumerated, never listed."""
    seen = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob(".auditctl/auditctl.db")):
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                yield path


def collect_shards(roots):
    """Every append-only NDJSON shard matching ``_artifacts/*/audit*/*.ndjson``."""
    seen = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("_artifacts/*/audit*/*.ndjson")):
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                yield path


def read_store_events(db_path):
    """Every row of ``audit_event`` as an event dict, with JSON columns parsed.

    Returns ``(events, error, unparsed)``. An unreadable store is an error, not an empty
    one. ``events`` is None for a store that was read and has no ``audit_event`` table.
    ``unparsed`` counts columns the JSON parser would not take; they stay strings, as
    does free text that merely starts like JSON.
    """
    events = []
    unparsed = 0
    try:
        # as_uri quotes "?" and "#", which would otherwise drop mode=ro.
        conn = sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return events, f"{db_path}: {exc}", unparsed
    try:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'audit_event' "
                            "AND type IN ('table', 'view')").fetchone():
            conn.close()
            return None, None, unparsed
        rows = conn.execute("SELECT * FROM audit_event").fetchall()
    except sqlite3.Error as exc:
        conn.close()
        return events, f"{db_path}: {exc}", unparsed
    for row in rows:
        event = {}
        for key in row.keys():
            value = row[key]
            if isinstance(value, str) and value[:1] in "{[":
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    pass
                except _UNPARSABLE:
                    unparsed += 1
            event[key] = value
        events.append(event)
    conn.close()
    return events, None, unparsed


def read_shard_events(path):
    """Every line of an NDJSON shard that parses to an object.

    Returns ``(events, error, unparsed)``, ``unparsed`` counting the other lines.
    """
    events = []
    unparsed = 0
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return events, f"{path}: {exc}", unparsed
    # "\n" only: splitlines() also breaks on U+2028 inside a JSON string.
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except _UNPARSABLE:
            event = None
        if isinstance(event, dict):
            events.append(event)
        else:
            unparsed += 1
    return events, None, unparsed


def candidate_documents(event):
    """The objects inside an audit event that could themselves be a schema instance.

    An event is an envelope. A capsule or a receipt travels *inside* it, under
    ``metadata``, ``payload`` or a JSON ``detail`` — so matching only the envelope
    would miss every contract that is carried rather than emitted.
    """
    documents = [event]
    for key in ("metadata", "payload", "detail", "resolved_context"):
        value = event.get(key)
        if isinstance(value, dict):
            documents.append(value)
            for nested in value.values():
                if isinstance(nested, dict):
                    documents.append(nested)
    return documents


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #


def matches(document, contract, checker):
    """Does ``document`` instantiate ``contract``? Returns the discriminator, or None."""
    if not isinstance(document, dict):
        return None
    if contract.token and document.get("schema_version") in contract.token:
        return "schema_version"
    if contract.schema_id and document.get("$schema") == contract.schema_id:
        return "$id"
    if contract.token and contract.token_required:
        # Every valid instance carries the required token, so shape may not stand in
        # for it: a near-miss (wrong version, right fields) is not an instance.
        # ``$id`` does not suppress the fallback; most producers never write $schema.
        return None
    if contract.structural and checker is not None:
        # A structural schema is closed, so these two tests are necessary conditions
        # of validity. They spare the full validator almost every document.
        keys = document.keys()
        properties = contract.schema.get("properties") or {}
        if any(k not in keys for k in contract.schema["required"]) or any(
                k not in properties for k in keys):
            return None
        try:
            if checker.validate(document, contract.schema) == []:
                return "structural"
        except Exception:
            return None
    return None


def _scalars_and_keys(value, out, depth=0):
    """Flatten a record to the strings a vocabulary token could be observed as."""
    if depth > 12:
        return
    if isinstance(value, dict):
        for key, nested in value.items():
            out.add(key)
            _scalars_and_keys(nested, out, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _scalars_and_keys(item, out, depth + 1)
    elif isinstance(value, str):
        out.add(value)


def event_strings(event):
    """Every string value and object key in the event."""
    strings = set()
    _scalars_and_keys(event, strings)
    return strings


def vocabulary_hits(strings, members):
    """Which vocabulary tokens an event's strings observe.

    Exact match on a value or key, or — for a token that is itself a prefix, like
    ``wi:`` — a value that starts with it.
    """
    hits = set()
    for token in members:
        if token in strings:
            hits.add(token)
        elif token.endswith(":") and any(s.startswith(token) for s in strings):
            hits.add(token)
    return hits


# --------------------------------------------------------------------------- #
# Build: one pass over the sources
# --------------------------------------------------------------------------- #


def default_catalog():
    state = os.environ.get("XDG_STATE_HOME", "")
    if not os.path.isabs(state):  # the XDG spec says to ignore a relative value
        state = Path.home() / ".local" / "state"
    return Path(state) / "agentops" / "producer-catalog.sqlite"


def _str(value):
    try:
        return str(value)
    except RecursionError:  # parsed, but too deeply nested to print
        return "?"


def spread_key(event):
    """What an event contributes to a spread: source, actor, day, subject."""
    subject = ""
    metadata = event.get("metadata")
    if isinstance(metadata, dict):
        for key in ("task_id", "session", "session_id", "repo_id"):
            if metadata.get(key) is not None:
                subject = f"{key}={_str(metadata[key])}"
                break
    return (_str(event.get("source") or "?"), _str(event.get("actor") or "?"),
            _str(event.get("ts") or "")[:10] or "?", subject)


def scan(workspace, *, extra_roots=(), auditctl_source=None):
    """Read every source once and return the rows of a catalog. Writes nothing."""
    workspace = Path(workspace).resolve()
    checker = _load_schema_check()

    roots = [workspace]
    projects_dir = workspace.parent / "_projects"
    if projects_dir.is_dir():
        for entry in sorted(projects_dir.iterdir()):
            if entry.is_dir() and (entry / "project.context.json").is_file():
                roots.append(entry)
    roots.extend(Path(r).resolve() for r in extra_roots)

    probe_errors = []

    contract_roots = discover_contract_roots(workspace)
    contracts = discover_schema_contracts(contract_roots, checker)
    probe_errors.extend(
        f"no contract root at {root}" for root in contract_roots if not root.is_dir()
    )
    if auditctl_source is None:
        auditctl_source = find_auditctl_validation(workspace)
    if auditctl_source is None:
        vocab_contracts, vocab_error = None, (
            "auditctl/validation.py not found; the vocabulary family could not be derived"
        )
    else:
        vocab_contracts, vocab_error = discover_vocabulary_contracts(Path(auditctl_source))
    auditctl_unread = vocab_contracts is None
    if vocab_error:
        probe_errors.append(vocab_error)
        vocab_contracts = [Contract(
            "auditctl-vocabularies", "vocabulary",
            Path(auditctl_source or "auditctl/validation.py"), undetermined=vocab_error)]
    contracts += vocab_contracts

    numbered = list(enumerate(contracts, start=1))
    schemas = [(n, c) for n, c in numbered if c.family == "schema" and not c.undetermined]
    vocabularies = [(n, c) for n, c in numbered
                    if c.family == "vocabulary" and not c.undetermined]
    instances = Counter()   # (contract, locus, tier, via)
    events = Counter()      # (contract or 0, type, source, actor, day, subject)

    def observe(locus, event):
        key = spread_key(event)
        event_type = event.get("type") or event.get("event_type")
        if isinstance(event_type, str) and event_type:
            events[(0, event_type, *key)] += 1
        documents = candidate_documents(event)
        for n, contract in schemas:
            for document in documents:
                how = matches(document, contract, checker)
                if how:
                    instances[(n, locus, "runtime", how)] += 1
                    events[(n, "", *key)] += 1
                    break
        strings = event_strings(event)
        for n, contract in vocabularies:
            hits = vocabulary_hits(strings, contract.members)
            if hits:
                events[(n, "", *key)] += 1
            for token in hits:
                instances[(n, locus, "runtime", token)] += 1

    stores = list(collect_audit_stores([workspace.parent] + roots))
    shards = list(collect_shards(roots))
    unreadable_events, unreadable_files = [], []
    stores_without_events = []
    unparsed_lines = unparsed_columns = unparsed_files = 0
    runtime_events = json_files = 0

    def observe_all(path, found):
        nonlocal runtime_events
        runtime_events += len(found)
        for event in found:
            observe(str(path), event)

    for store in stores:
        found, error, unparsed = read_store_events(store)
        unparsed_columns += unparsed
        if error:
            unreadable_events.append(error)
        elif found is None:
            stores_without_events.append(str(store))
        else:
            observe_all(store, found)
    for shard in shards:
        found, error, unparsed = read_shard_events(shard)
        unparsed_lines += unparsed
        if error:
            unreadable_events.append(error)
        else:
            observe_all(shard, found)

    for path in collect_json_files(roots):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except _UNPARSABLE:
            unparsed_files += 1
            continue
        except OSError as exc:
            unreadable_files.append(f"{path}: {exc}")
            continue
        json_files += 1
        locus, tier = str(path), locus_tier(path)
        for n, contract in schemas:
            how = matches(document, contract, checker)
            if how:
                instances[(n, locus, tier, how)] += 1

    meta = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "workspace": str(workspace),
        "roots": [str(r) for r in roots],
        "audit_stores": [str(s) for s in stores],
        "shards": len(shards),
        "runtime_events": runtime_events,
        "json_files": json_files,
        "auditctl_validation_source": str(auditctl_source) if auditctl_source else None,
        "auditctl_unread": auditctl_unread,
        "probe_errors": probe_errors + unreadable_events + unreadable_files,
        "unreadable_event_sources": len(unreadable_events),
        "unreadable_json_files": len(unreadable_files),
        "stores_without_events": stores_without_events,
        "unparsed_shard_lines": unparsed_lines,
        "unparsed_store_columns": unparsed_columns,
        "unparsed_json_files": unparsed_files,
    }
    return meta, numbered, instances, events


def _text(value):
    """SQLite refuses lone surrogates, which paths and parsed JSON can both carry."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    return value


def write_catalog(catalog, meta, numbered, instances, events):
    """Write beside ``catalog`` and rename, so a failed build leaves the old one alone."""
    catalog.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(  # mkstemp creates the file 0600
        prefix=f".{catalog.name}.", suffix=".tmp", dir=catalog.parent)
    os.close(handle)
    try:
        conn = sqlite3.connect(temporary)
        try:
            conn.executescript(_TABLES)
            conn.executemany(
                "INSERT INTO contract VALUES (?,?,?,?,?,?,?,?)",
                [(n, _text(c.contract_id), c.family, _text(str(c.source)),
                  json.dumps(c.discriminators), _text(c.undetermined),
                  json.dumps(c.members), json.dumps(c.aliases)) for n, c in numbered])
            conn.executemany(
                "INSERT INTO instance VALUES (?,?,?,?,?)",
                [(*map(_text, key), count) for key, count in instances.items()])
            conn.executemany(
                "INSERT INTO event VALUES (?,?,?,?,?,?,?)",
                [(*map(_text, key), count) for key, count in events.items()])
            conn.executemany(
                "INSERT INTO meta VALUES (?,?)",
                [(key, json.dumps(value)) for key, value in meta.items()])
            conn.execute(f"PRAGMA user_version = {FORMAT_VERSION}")
            conn.commit()
        finally:
            conn.close()
        os.replace(temporary, catalog)
    finally:
        Path(temporary).unlink(missing_ok=True)


def build(workspace, catalog, **options):
    meta, numbered, instances, events = scan(workspace, **options)
    write_catalog(Path(catalog), meta, numbered, instances, events)
    return meta


# --------------------------------------------------------------------------- #
# Query: the catalog alone, never the sources
# --------------------------------------------------------------------------- #


class CatalogError(Exception):
    """The catalog cannot answer: missing, incomplete or another format."""


def concentration(conn, contract, event_type=""):
    """How narrow the runtime evidence is, as counts rather than a verdict.

    ``narrow`` (one source, one day, at most one subject) describes a fixture and a
    young contract alike; this does not guess which. None when there are no events.
    """
    rows = conn.execute(
        "SELECT source, actor, day, subject, count FROM event WHERE contract = ? AND type = ?",
        (contract, event_type)).fetchall()
    if not rows:
        return None
    sources, actors, days, subjects, counts = (list(column) for column in zip(*rows))
    subjects = sorted(set(subjects) - {""})
    return {
        "events": sum(counts),
        "sources": sorted(set(sources)),
        "actors": sorted(set(actors)),
        "days": sorted(set(days)),
        "subjects": subjects,
        "narrow": len(set(sources)) == 1 and len(set(days)) == 1 and len(subjects) <= 1,
    }


def _condense(instances, limit=5):
    """Cap the loci listed, so one busy store cannot bury the rest."""
    if len(instances) <= limit:
        return instances
    return instances[:limit] + [{"locus": f"... and {len(instances) - limit} more loci",
                                 "tier": "", "via": "", "count": 0}]


def _finding(conn, row):
    n, name, family, source, discriminators, undetermined, members, aliases = row
    finding = {"contract": name, "family": family, "source": source,
               "discriminators": json.loads(discriminators)}
    if undetermined:
        return {**finding, "state": "cannot-determine", "reason": undetermined,
                "instances": [], "tiers": {}}
    if family == "vocabulary":
        members = json.loads(members)
        instances = [
            {"locus": locus, "tier": "runtime", "via": token}
            for token, locus in conn.execute(
                "SELECT via, MIN(locus) FROM instance WHERE contract = ? "
                "GROUP BY via ORDER BY via", (n,))
        ]
        observed = [i["via"] for i in instances]
        return {
            **finding, "members": members, "aliases": json.loads(aliases),
            "state": "produced" if observed else "no-instance",
            "instances": instances,
            "tiers": {"runtime": len(instances)} if instances else {},
            "observed": observed,
            "unobserved": [m for m in members if m not in observed],
            "concentration": concentration(conn, n),
        }
    totals = dict(conn.execute(
        "SELECT tier, SUM(count) FROM instance WHERE contract = ? GROUP BY tier", (n,)))
    tiers = {tier: totals[tier] for tier in LOCUS_TIERS if tier in totals}
    if PRODUCING_TIERS & tiers.keys():
        state = "produced"
    else:
        state = "examples-only" if tiers else "no-instance"
    instances = [
        {"locus": locus, "tier": tier, "via": via, "count": count}
        for locus, tier, via, count in conn.execute(
            "SELECT locus, tier, via, count FROM instance WHERE contract = ? "
            "ORDER BY locus, tier, via", (n,))
    ]
    return {**finding, "state": state, "instances": _condense(instances), "tiers": tiers,
            "concentration": concentration(conn, n)}


def _account_for_unread(finding, event_sources, json_files):
    """Withhold, or qualify, what unread sources could overturn."""
    if finding["family"] == "vocabulary":  # looked for in events only
        unread, what = event_sources, "audit store(s) or shard(s)"
    else:
        unread, what = event_sources + json_files, "source(s)"
    if not unread:
        return
    if finding["state"] in ("no-instance", "examples-only"):
        finding["state"] = "cannot-determine"
        finding["reason"] = (f"{unread} {what} could not be read and may hold an instance; "
                             "see the probe errors")
    elif finding["state"] == "produced" and finding.get("unobserved"):
        finding["unread_sources"] = unread  # "unobserved" means: not in what was read


def _answer(conn):
    meta = {key: json.loads(value) for key, value in conn.execute("SELECT key, value FROM meta")}
    findings = [_finding(conn, row) for row in conn.execute("SELECT * FROM contract ORDER BY id")]
    for finding in findings:
        _account_for_unread(finding, meta["unreadable_event_sources"],
                            meta["unreadable_json_files"])
    findings.sort(key=lambda f: (STATES.index(f["state"]), f["family"], f["contract"]))
    observed = dict(conn.execute(
        "SELECT type, SUM(count) AS total FROM event WHERE contract = 0 "
        "GROUP BY type ORDER BY total DESC, type"))
    return {
        "event_types": {
            "declared_vocabulary": None,
            "declaration_note": NO_DECLARED_EVENT_TYPE_VOCABULARY
            if not meta["auditctl_unread"]
            else "auditctl source not found or not readable; the declaration could not be "
                 "checked either way",
            "observed": observed,
            "spread": {name: concentration(conn, 0, name) for name in observed},
        },
        "workspace": meta["workspace"],
        "roots": meta["roots"],
        "corpus": {key: meta[key]
                   for key in ("audit_stores", "shards", "runtime_events", "json_files",
                               "unreadable_event_sources", "unreadable_json_files",
                               "stores_without_events", "unparsed_shard_lines",
                               "unparsed_store_columns", "unparsed_json_files")},
        "auditctl_validation_source": meta["auditctl_validation_source"],
        "probe_errors": meta["probe_errors"],
        "findings": findings,
        "summary": {state: sum(1 for f in findings if f["state"] == state) for state in STATES},
        "built_at": meta["built_at"],
    }


def query(catalog):
    """The full finding record, from the catalog alone."""
    catalog = Path(catalog)
    if not catalog.is_file():
        raise CatalogError(f"no catalog at {catalog}; run `producer-catalog build` first")
    try:
        conn = sqlite3.connect(f"{catalog.resolve().as_uri()}?mode=ro", uri=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != FORMAT_VERSION:
                raise CatalogError(
                    f"{catalog} has format version {version}, this reads {FORMAT_VERSION} "
                    "(0 means an incomplete catalog); run `producer-catalog build`")
            return _answer(conn)
        finally:
            conn.close()
    except (sqlite3.Error, KeyError, ValueError) as exc:
        raise CatalogError(
            f"{catalog} is incomplete or not a catalog ({exc!r}); "
            "run `producer-catalog build`") from exc


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #

_HEADINGS = {
    "no-instance": "DECLARED, NO INSTANCE ANYWHERE",
    "examples-only": "EXAMPLES ONLY -- the shape of a producer, without one",
    "produced": "PRODUCED IN ANGER",
    "cannot-determine": "CANNOT DETERMINE -- the probe did not run, which is not a negative result",
}


def render(result):
    lines = []
    corpus = result["corpus"]
    lines.append(f"contract producers -- {result['workspace']}")
    lines.append(f"  catalog built {result['built_at']}")
    lines.append(
        f"  corpus: {len(corpus['audit_stores'])} audit store(s), {corpus['shards']} shard(s), "
        f"{corpus['runtime_events']} event record(s), {corpus['json_files']} JSON file(s)"
    )
    lines.append(
        "  (an event indexed in a store and appended to a shard is two records here; "
        "loci are counted, not distinct events)"
    )
    lines.append(
        f"  {corpus['unreadable_event_sources']} unreadable store(s)/shard(s), "
        f"{corpus['unreadable_json_files']} unreadable JSON file(s), "
        f"{len(corpus['stores_without_events'])} audit store(s) without events; unparsed: "
        f"{corpus['unparsed_shard_lines']} shard line(s), "
        f"{corpus['unparsed_store_columns']} store column(s), "
        f"{corpus['unparsed_json_files']} JSON file(s)"
    )
    lines.append(f"  auditctl vocabularies from: {result['auditctl_validation_source'] or 'NOT FOUND'}")
    summary = result["summary"]
    lines.append("  " + "  ".join(f"{state}={summary[state]}" for state in STATES))
    for error in result["probe_errors"]:
        lines.append(f"  ! probe error: {error}")
    lines.append("")

    for state in STATES:
        findings = [f for f in result["findings"] if f["state"] == state]
        if not findings:
            continue
        lines.append(f"{_HEADINGS[state]}  ({len(findings)})")
        for finding in findings:
            lines.append(f"  {finding['contract']}  [{finding['family']}]  {finding['source']}")
            if finding.get("reason"):
                lines.append(f"      reason: {finding['reason']}")
            if finding["family"] == "vocabulary" and state != "cannot-determine":
                observed = finding["observed"]
                unobserved = finding["unobserved"]
                lines.append(
                    f"      {len(observed)}/{len(observed) + len(unobserved)} tokens observed"
                )
                if unobserved:
                    unread = finding.get("unread_sources")
                    label = (f"not seen in the sources that were read ({unread} unreadable)"
                             if unread else "never observed")
                    lines.append(f"      {label}: {', '.join(unobserved)}")
            spread = finding.get("concentration")
            if spread:
                detail = (
                    f"{spread['events']} event(s), "
                    f"{len(spread['sources'])} source(s), {len(spread['days'])} day(s)"
                )
                if spread["subjects"]:
                    detail += f", subject(s): {', '.join(spread['subjects'][:3])}"
                lines.append(f"      spread: {detail}")
                if spread["narrow"]:
                    lines.append(
                        "      NARROW -- one source, one day, one subject. Consistent with a "
                        "fixture or a single rehearsal as much as with a working producer; "
                        "this check does not guess which."
                    )
            for instance in finding["instances"][:5]:
                if not instance.get("tier"):
                    lines.append(f"      {instance['locus']}")
                    continue
                count = instance.get("count")
                suffix = f" x{count}" if count and count > 1 else ""
                lines.append(
                    f"      {instance['tier']}: {instance['locus']} (via {instance['via']}){suffix}"
                )
        lines.append("")

    census = result["event_types"]
    lines.append(f"EVENT TYPES OBSERVED  ({len(census['observed'])})")
    lines.append(f"  {census['declaration_note']}")
    spreads = census.get("spread") or {}
    for event_type, count in census["observed"].items():
        spread = spreads.get(event_type)
        note = ""
        if spread:
            note = (
                f"   [{len(spread['sources'])} src, {len(spread['days'])} day, "
                f"{len(spread['subjects'])} subj]"
            )
            if spread["narrow"]:
                subject = spread["subjects"][0] if spread["subjects"] else "one subject"
                note = f"   [NARROW: 1 src, 1 day, {subject}]"
        lines.append(f"      {count:>6}  {event_type}{note}")
    lines.append("")
    return _text("\n".join(lines))  # paths need not be valid UTF-8


def main(argv=None):
    try:
        return _run(argv)
    except Exception:  # an uncaught error would exit 1, which means a --fail-on hit
        traceback.print_exc()
        return 2


def _run(argv):
    parser = argparse.ArgumentParser(
        prog="agentops producer-catalog", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    building = commands.add_parser("build", help="read the sources into a catalog")
    building.add_argument("--workspace", default=".", help="workspace root (default: CWD)")
    building.add_argument("--root", action="append", default=[],
                          help="extra search root for instances; repeatable")
    building.add_argument("--auditctl-source",
                          help="path to auditctl/validation.py (default: derived)")
    asking = commands.add_parser("query", help="report from the catalog")
    asking.add_argument("--json", action="store_true", help="emit the findings as JSON")
    asking.add_argument("--fail-on", default="",
                        help="comma-separated states that make this exit 1; default none")
    for command in (building, asking):
        command.add_argument("--catalog", type=Path, default=default_catalog(),
                             help="catalog file (default: %(default)s)")
    args = parser.parse_args(argv)

    if args.command == "build":
        if not Path(args.workspace).is_dir():
            print(f"not a directory: {args.workspace}", file=sys.stderr)
            return 2
        for root in args.root:
            if not Path(root).is_dir():
                print(_text(f"--root is not a directory: {root}"), file=sys.stderr)
                return 2
        source = Path(args.auditctl_source) if args.auditctl_source else None
        try:
            meta = build(args.workspace, args.catalog,
                         extra_roots=args.root, auditctl_source=source)
        except (OSError, sqlite3.Error) as exc:
            print(f"build failed, catalog unchanged: {exc}", file=sys.stderr)
            return 2
        print(_text(
            f"built {args.catalog}: {meta['runtime_events']} event record(s), "
            f"{meta['json_files']} JSON file(s), {len(meta['probe_errors'])} probe error(s)"))
        return 0

    fail_on = {s.strip() for s in args.fail_on.split(",") if s.strip()}
    unknown = fail_on - set(STATES)
    if unknown:
        print(f"unknown state(s) for --fail-on: {', '.join(sorted(unknown))}; "
              f"known: {', '.join(STATES)}", file=sys.stderr)
        return 2
    try:
        result = query(args.catalog)
    except CatalogError as exc:
        print(exc, file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2) if args.json else render(result))

    hit = [f["contract"] for f in result["findings"] if f["state"] in fail_on]
    if hit:
        print(f"\n{len(hit)} contract(s) in a state named by --fail-on: {', '.join(hit)}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
