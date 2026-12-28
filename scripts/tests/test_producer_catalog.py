"""The producer catalog must discriminate, or it is another declaration with no producer.

A check that reports every contract "produced" is indistinguishable from one that
works, and it would be a particularly embarrassing failure here: this check exists
to find contracts nobody exercises, so a check that cannot tell them apart is its
own first finding.

Every case below therefore pairs a state with a control in the same synthetic
workspace. ``test_the_four_states_are_distinguished_in_one_workspace`` is the
falsifier: it builds one workspace containing all four states at once and fails the
moment any two of them collapse into each other.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

try:
    import pytest
except ImportError as exc:  # pragma: no cover - depends on the host interpreter
    # These are pytest-style tests (fixtures/parametrize). The registered
    # full-suite command is `python -m unittest discover`, which cannot run
    # them and must stay cold-green on a host without pytest: report a skip
    # instead of an import error. Run them with `python -m pytest`.
    import unittest

    raise unittest.SkipTest(f"pytest-style module needs pytest: {exc}") from exc

HERE = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(__file__).resolve().parents[1] / "producer_catalog.py"

_spec = importlib.util.spec_from_file_location("producer_catalog", SCRIPT)
producers = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules[_spec.name] = producers  # dataclass looks its module up here
_spec.loader.exec_module(producers)


# --------------------------------------------------------------------------- #
# Fixtures: a workspace shaped like agentops, small enough to reason about
# --------------------------------------------------------------------------- #


def _schema(token=None, required=("alpha", "beta"), properties=None, closed=True):
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": list(required),
        "properties": properties or {"alpha": {"type": "string"}, "beta": {"type": "string"}},
    }
    if closed:
        schema["additionalProperties"] = False
    if token:
        schema["properties"]["schema_version"] = {"const": token}
        schema["required"] = ["schema_version", *schema["required"]]
    return schema


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "schemas").mkdir(parents=True)
    return root


def _validation_source(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "auditctl" / "auditctl" / "validation.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


EMPTY_VALIDATION = "X = 1\n"


def _store(root: Path, rows) -> Path:
    """A minimal auditctl store with the columns the checker reads."""
    path = root / ".auditctl" / "auditctl.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE audit_event (id TEXT PRIMARY KEY, ts TEXT, type TEXT, actor TEXT,"
        " summary TEXT, refs TEXT, source TEXT, metadata TEXT)"
    )
    for index, row in enumerate(rows):
        conn.execute(
            "INSERT INTO audit_event VALUES (?,?,?,?,?,?,?,?)",
            (
                f"ad:{index}",
                "2026-08-30T00:00:00Z",
                row.get("type", "workflow.session"),
                "test",
                "summary",
                json.dumps(row.get("refs", [])),
                "test",
                json.dumps(row.get("metadata", {})),
            ),
        )
    conn.commit()
    conn.close()
    return path


def _catalog(workspace: Path) -> Path:
    return workspace.parent / "state" / "catalog.sqlite"


def _run(workspace: Path, validation: Path):
    """Build a catalog from the workspace, then answer from the catalog."""
    catalog = _catalog(workspace)
    producers.build(workspace, catalog, auditctl_source=validation)
    return producers.query(catalog)


def _main(workspace: Path, validation: Path, *query_args: str) -> int:
    catalog = str(_catalog(workspace))
    assert producers.main(["build", "--workspace", str(workspace), "--catalog", catalog,
                           "--auditctl-source", str(validation)]) == 0
    return producers.main(["query", "--catalog", catalog, *query_args])


def _state(result, contract):
    for finding in result["findings"]:
        if finding["contract"] == contract:
            return finding["state"]
    raise AssertionError(f"{contract} absent from findings: "
                         f"{[f['contract'] for f in result['findings']]}")


# --------------------------------------------------------------------------- #
# The four states, one at a time
# --------------------------------------------------------------------------- #


def test_a_schema_with_no_instance_anywhere_is_no_instance(workspace, tmp_path):
    _write(workspace / "schemas/ghost.schema.json", _schema(token="ghost/v1"))

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    assert _state(result, "ghost") == "no-instance"


def test_a_schema_whose_only_instance_is_its_own_example_is_examples_only(workspace, tmp_path):
    """The session-capsule case: a schema, an example beside it, and nothing else."""
    _write(workspace / "schemas/capsule.schema.json", _schema(token="capsule/v1"))
    _write(
        workspace / "schemas/capsule.example.json",
        {"schema_version": "capsule/v1", "alpha": "a", "beta": "b"},
    )

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    assert _state(result, "capsule") == "examples-only"


def test_examples_only_is_not_reported_as_produced(workspace, tmp_path):
    """The single assertion this whole check turns on. An example is not a producer."""
    _write(workspace / "schemas/capsule.schema.json", _schema(token="capsule/v1"))
    _write(
        workspace / "schemas/capsule.example.json",
        {"schema_version": "capsule/v1", "alpha": "a", "beta": "b"},
    )

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    assert _state(result, "capsule") != "produced"


def test_a_schema_with_an_artifact_instance_is_produced(workspace, tmp_path):
    _write(workspace / "schemas/note.schema.json", _schema(token="note/v1"))
    _write(
        workspace / "_artifacts/scope/notes/abc.json",
        {"schema_version": "note/v1", "alpha": "a", "beta": "b"},
    )

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    finding = next(f for f in result["findings"] if f["contract"] == "note")
    assert finding["state"] == "produced"
    assert finding["tiers"] == {"artifact": 1}


def test_a_schema_carried_inside_an_audit_event_is_produced(workspace, tmp_path):
    """A capsule travelling in an event's metadata is an instance, not an envelope."""
    _write(workspace / "schemas/note.schema.json", _schema(token="note/v1"))
    _store(workspace, [{"metadata": {"schema_version": "note/v1", "alpha": "a", "beta": "b"}}])

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    finding = next(f for f in result["findings"] if f["contract"] == "note")
    assert finding["state"] == "produced"
    assert finding["tiers"] == {"runtime": 1}


def test_an_unparseable_schema_is_cannot_determine_not_no_instance(workspace, tmp_path):
    """The workspace rule: a probe that could not run is not a negative result."""
    broken = workspace / "schemas/broken.schema.json"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text('{"type": "object", "required": ["a"', encoding="utf-8")

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    finding = next(f for f in result["findings"] if f["contract"] == "broken")
    assert finding["state"] == "cannot-determine"
    assert "does not parse" in finding["reason"]


def test_an_undiscriminating_schema_is_cannot_determine(workspace, tmp_path):
    """An open schema with no version token matches everything, which proves nothing."""
    _write(workspace / "schemas/loose.schema.json",
           _schema(closed=False, required=["alpha"]))
    _write(workspace / "_artifacts/scope/anything.json", {"alpha": "a", "gamma": "g"})

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    finding = next(f for f in result["findings"] if f["contract"] == "loose")
    assert finding["state"] == "cannot-determine"
    assert "no derivable discriminator" in finding["reason"]


@pytest.mark.parametrize("body,reason,note", [
    (None, "cannot read", "could not be checked"),
    (b"def broken(:\n", "cannot read", "could not be checked"),
    (b"\xff\xfe", "cannot read", "could not be checked"),
    (b"X = 1\n", "no recognised vocabulary constant", "declares no event-type vocabulary"),
], ids=["missing", "syntax-error", "not-utf8", "no-constant"])
def test_an_underivable_vocabulary_family_is_one_cannot_determine_finding(
        workspace, tmp_path, body, reason, note):
    validation = tmp_path / "validation.py"
    if body is not None:
        validation.write_bytes(body)

    result = _run(workspace, validation)

    finding = next(f for f in result["findings"] if f["contract"] == "auditctl-vocabularies")
    assert finding["state"] == "cannot-determine"
    assert reason in finding["reason"]
    assert finding["reason"] in result["probe_errors"]
    assert note in result["event_types"]["declaration_note"]
    assert result["summary"]["cannot-determine"] == 1
    assert _main(workspace, validation, "--fail-on", "cannot-determine") == 1


def test_an_unfindable_auditctl_source_is_a_finding_too(workspace):
    result = producers.build(workspace, _catalog(workspace))

    assert result["auditctl_validation_source"] is None
    finding, = producers.query(_catalog(workspace))["findings"]
    assert (finding["contract"], finding["state"]) == ("auditctl-vocabularies", "cannot-determine")
    assert "could not be derived" in finding["reason"]


# --------------------------------------------------------------------------- #
# The falsifier
# --------------------------------------------------------------------------- #


def test_the_four_states_are_distinguished_in_one_workspace(workspace, tmp_path):
    """One workspace, four contracts, four different answers.

    This is the test that fails if the check stops discriminating. Collapsing any
    pair of states -- treating an example as a producer, folding cannot-determine
    into no-instance, reporting everything produced -- breaks it.
    """
    _write(workspace / "schemas/produced.schema.json", _schema(token="produced/v1"))
    _write(workspace / "_artifacts/scope/real.json",
           {"schema_version": "produced/v1", "alpha": "a", "beta": "b"})

    _write(workspace / "schemas/illustrated.schema.json", _schema(token="illustrated/v1"))  # gitleaks:allow
    _write(workspace / "schemas/illustrated.example.json",
           {"schema_version": "illustrated/v1", "alpha": "a", "beta": "b"})  # gitleaks:allow

    _write(workspace / "schemas/named.schema.json", _schema(token="named/v1"))

    broken = workspace / "schemas/unreadable.schema.json"
    broken.write_text("{not json", encoding="utf-8")

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    assert _state(result, "produced") == "produced"
    assert _state(result, "illustrated") == "examples-only"
    assert _state(result, "named") == "no-instance"
    assert _state(result, "unreadable") == "cannot-determine"
    assert result["summary"] == {
        "no-instance": 1, "examples-only": 1, "produced": 1,
        "cannot-determine": 2,  # the broken schema, and the empty vocabulary source
    }


def test_a_permissive_schema_does_not_silently_match_every_document(workspace, tmp_path):
    """Structural matching is only allowed to speak when the schema is tight."""
    _write(workspace / "schemas/tight.schema.json", _schema())
    _write(workspace / "_artifacts/scope/unrelated.json", {"totally": "different", "shape": 1})

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    assert _state(result, "tight") == "no-instance"


def test_a_near_miss_version_is_not_counted_as_the_version_it_is_not(workspace, tmp_path):
    _write(workspace / "schemas/note.schema.json", _schema(token="note/v2"))
    _write(workspace / "_artifacts/scope/old.json",
           {"schema_version": "note/v1", "alpha": "a", "beta": "b"})

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    assert _state(result, "note") == "no-instance"


def test_a_schema_id_alone_does_not_make_a_contract_determinable(workspace, tmp_path):
    """``$id`` names the schema, not the instance.

    A regression guard with a measured cause: while ``$id`` counted as a
    discriminator, ``capability-receipt`` was reported ``no-instance`` with a real
    receipt sitting in ``_artifacts/agentops/capability/receipts/``. Nothing in this
    workspace writes a matching ``$schema`` into its output, so an ``$id``-only
    schema is one the check cannot answer -- which is ``cannot-determine``, not "no".
    """
    _write(workspace / "schemas/opaque.schema.json", {
        "$id": "https://agentops.local/schemas/opaque.schema.json",
        "type": "object",
        "additionalProperties": False,
        "required": ["alpha", "beta"],
        "properties": {"alpha": {"type": ["string", "null"]}, "beta": {"type": "string"}},
    })

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    assert _state(result, "opaque") == "cannot-determine"


def test_a_string_version_enum_names_the_contract():
    """``capability-receipt`` reads v1 and v2. One contract, two names."""
    schema = {"properties": {"schema_version": {
        "enum": ["capability-receipt/v1", "capability-receipt/v2"]}}}

    assert producers._identity_tokens(schema) == (
        "capability-receipt/v1", "capability-receipt/v2")


def test_an_integer_version_enum_does_not_name_the_contract():
    """``manifest`` declares ``schema_version: {enum: [1, 2]}``; 1 identifies nothing."""
    schema = {"properties": {"schema_version": {"type": "integer", "enum": [1, 2]}}}

    assert producers._identity_tokens(schema) == ()


def test_any_accepted_version_counts_as_an_instance(workspace, tmp_path):
    schema = _schema(token="receipt/v1")
    schema["properties"]["schema_version"] = {"enum": ["receipt/v1", "receipt/v2"]}
    _write(workspace / "schemas/receipt.schema.json", schema)
    _write(workspace / "_artifacts/scope/r.json",
           {"schema_version": "receipt/v2", "alpha": "a", "beta": "b"})

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    assert _state(result, "receipt") == "produced"


# --------------------------------------------------------------------------- #
# Vocabulary contracts, derived by ast from auditctl's source
# --------------------------------------------------------------------------- #


VOCAB_SOURCE = """
COLOURS = frozenset({"red", "blue"})
PREFIXES = ("wi:", "ka:")
BOUNDS = {"phase": 32, "session": 128}
ALIAS_OF_COLOURS = COLOURS
lowercase = frozenset({"ignored"})
MIXED = frozenset({"a", 1})
"""


def test_vocabularies_are_derived_from_source_not_imported(workspace, tmp_path):
    contracts, error = producers.discover_vocabulary_contracts(
        _validation_source(tmp_path, VOCAB_SOURCE)
    )

    assert error is None
    names = {c.contract_id for c in contracts}
    assert names == {"COLOURS", "PREFIXES", "BOUNDS"}
    assert dict((c.contract_id, c.members) for c in contracts)["BOUNDS"] == ("phase", "session")


def test_an_alias_is_not_a_second_contract(tmp_path):
    contracts, _ = producers.discover_vocabulary_contracts(
        _validation_source(tmp_path, VOCAB_SOURCE)
    )

    colours = next(c for c in contracts if c.contract_id == "COLOURS")
    assert colours.aliases == ("ALIAS_OF_COLOURS",)
    assert "ALIAS_OF_COLOURS" not in {c.contract_id for c in contracts}


def test_an_unobserved_vocabulary_is_no_instance(workspace, tmp_path):
    _store(workspace, [{"type": "workflow.session", "metadata": {"cost": 1}}])

    result = _run(workspace, _validation_source(tmp_path, VOCAB_SOURCE))

    assert _state(result, "COLOURS") == "no-instance"


def test_an_observed_vocabulary_token_makes_it_produced_and_names_the_rest(workspace, tmp_path):
    _store(workspace, [{"type": "workflow.session", "metadata": {"colour": "red"}}])

    result = _run(workspace, _validation_source(tmp_path, VOCAB_SOURCE))

    finding = next(f for f in result["findings"] if f["contract"] == "COLOURS")
    assert finding["state"] == "produced"
    assert finding["observed"] == ["red"]
    assert finding["unobserved"] == ["blue"]


def test_a_prefix_token_is_observed_by_prefix(workspace, tmp_path):
    _store(workspace, [{"refs": ["wi:agentops#1"]}])

    result = _run(workspace, _validation_source(tmp_path, VOCAB_SOURCE))

    finding = next(f for f in result["findings"] if f["contract"] == "PREFIXES")
    assert finding["observed"] == ["wi:"]


def test_a_field_name_vocabulary_is_observed_as_a_key(workspace, tmp_path):
    """ENVELOPE_FIELDS names fields, not values; matching values alone would miss it."""
    _store(workspace, [{"metadata": {"phase": "review"}}])

    result = _run(workspace, _validation_source(tmp_path, VOCAB_SOURCE))

    finding = next(f for f in result["findings"] if f["contract"] == "BOUNDS")
    assert "phase" in finding["observed"]


# --------------------------------------------------------------------------- #
# The event-type census: the inverse measurement
# --------------------------------------------------------------------------- #


def test_the_census_counts_producers_that_have_no_declared_type(workspace, tmp_path):
    _store(workspace, [
        {"type": "workflow.session"},
        {"type": "workflow.session"},
        {"type": "dispatch.exit", "metadata": {"terminal_reason": "crash-inferred"}},
    ])

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    census = result["event_types"]
    assert census["declared_vocabulary"] is None
    assert census["observed"] == {"workflow.session": 2, "dispatch.exit": 1}


# --------------------------------------------------------------------------- #
# Exit codes: an instrument by default, a bar only when a caller names a subject
# --------------------------------------------------------------------------- #


def test_it_exits_zero_even_when_nothing_is_produced(workspace, tmp_path, capsys):
    _write(workspace / "schemas/ghost.schema.json", _schema(token="ghost/v1"))

    code = _main(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    assert code == 0
    out = capsys.readouterr().out
    assert "no-instance" in out
    assert "catalog built " in out


def test_fail_on_turns_it_into_a_gate_for_a_caller_that_names_one(workspace, tmp_path):
    _write(workspace / "schemas/ghost.schema.json", _schema(token="ghost/v1"))
    validation = _validation_source(tmp_path, EMPTY_VALIDATION)

    assert _main(workspace, validation, "--fail-on", "no-instance") == 1


def test_fail_on_does_not_fire_on_a_state_that_is_absent(workspace, tmp_path):
    _write(workspace / "schemas/note.schema.json", _schema(token="note/v1"))
    _write(workspace / "_artifacts/scope/real.json",
           {"schema_version": "note/v1", "alpha": "a", "beta": "b"})
    validation = _validation_source(tmp_path, EMPTY_VALIDATION)

    assert _main(workspace, validation, "--fail-on", "no-instance,examples-only") == 0


def test_an_unknown_fail_on_state_is_a_usage_error(tmp_path, capsys):
    code = producers.main([
        "query", "--catalog", str(tmp_path / "c.sqlite"), "--fail-on", "probably-fine",
    ])

    assert code == 2
    assert "unknown state" in capsys.readouterr().err


def test_a_missing_workspace_is_a_usage_error(tmp_path):
    catalog = tmp_path / "c.sqlite"

    assert producers.main(["build", "--workspace", "/nonexistent/workspace",
                           "--catalog", str(catalog)]) == 2
    assert not catalog.exists()


def test_json_output_is_machine_readable(workspace, tmp_path, capsys):
    _write(workspace / "schemas/ghost.schema.json", _schema(token="ghost/v1"))
    validation = _validation_source(tmp_path, EMPTY_VALIDATION)
    _main(workspace, validation)
    capsys.readouterr()

    producers.main(["query", "--catalog", str(_catalog(workspace)), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["no-instance"] == 1
    assert payload["built_at"]


# --------------------------------------------------------------------------- #
# Locus classification
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("relative,expected", [
    ("schemas/x.example.json", "example"),
    ("schemas/tests/fixture.json", "example"),
    ("schemas/execution-plan/fixtures/bindings.json", "example"),
    ("_artifacts/agentops/model/claim-a.json", "artifact"),
    ("docs/evidence/packets/V5.json", "artifact"),
    ("schemas/role-presets/planner.json", "committed"),
])
def test_locus_tiers(relative, expected):
    assert producers.locus_tier(Path("/ws") / relative) == expected


# --------------------------------------------------------------------------- #
# The live workspace: the check must reproduce the two known cases
# --------------------------------------------------------------------------- #


LIVE = ROOT  # the agentops repository root
LIVE_CAPSULE = LIVE / "session-mechanization" / "session-capsule.schema.json"


def _committed_copy(destination: Path) -> Path:
    """The committed JSON and shards of this repository, with nothing around them."""
    names = subprocess.run(["git", "-C", str(LIVE), "ls-files", "-z", "*.json", "*.ndjson"],
                           capture_output=True, check=True, text=True).stdout.split("\0")
    for name in filter(None, names):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(LIVE / name, target, follow_symlinks=False)
    return destination


@pytest.mark.skipif(not LIVE_CAPSULE.is_file() or not (LIVE / ".git").exists(),
                    reason="not running inside an agentops checkout")
def test_on_the_live_workspace_session_capsule_is_not_produced_and_something_is(tmp_path):
    """The two controls the brief demands, measured against the committed tree.

    ``session-capsule`` is known unproduced -- ``docs/contracts/session-resolved-context.md``
    says it "has never emitted an instance" -- and ``workflow.session`` is the most
    written event type on record. If this check reported both the same way it would
    be worthless, so it is asserted that it does not. It reads a copy, so stores that
    happen to lie around the checkout cannot change the answer.
    """
    workspace = _committed_copy(tmp_path / "live" / "agentops")
    producers.build(workspace, tmp_path / "catalog.sqlite")
    result = producers.query(tmp_path / "catalog.sqlite")

    assert _state(result, "session-capsule") in {"examples-only", "no-instance"}
    assert result["event_types"]["observed"].get("workflow.session", 0) > 100
    assert result["summary"]["produced"] > 0
    assert result["summary"]["no-instance"] > 0


# --------------------------------------------------------------------------- #
# Runtime spread: a count alone reads a fixture as a producer
# --------------------------------------------------------------------------- #


def _spread(workspace, tmp_path, events):
    """The spread the query reports for these events, via a real store and catalog."""
    _write(workspace / "schemas/note.schema.json", _schema(token="note/v1"))
    shard = workspace / "_artifacts/scope/audit/events.ndjson"
    shard.parent.mkdir(parents=True)
    shard.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))
    return result, result["event_types"]["spread"].get("x")


def _spread_event(source, ts, subject, event_type="x"):
    return {"type": event_type, "source": source, "actor": source, "ts": ts,
            "metadata": {"task_id": subject}}


def test_one_source_one_day_one_subject_is_narrow(workspace, tmp_path):
    """One fixture run and one rehearsal look like this.

    Read as a bare count it is a working producer; read with its spread it is one run.
    The check still does not call it a test, so it reports the shape only.
    """
    events = [_spread_event("hybrid-dispatch", f"2026-08-29T10:0{i}:00Z", "EX-1") for i in range(5)]
    _, spread = _spread(workspace, tmp_path, events)
    assert spread["narrow"] is True
    assert spread["events"] == 5
    assert spread["subjects"] == ["task_id=EX-1"]


def test_many_subjects_over_many_days_is_not_narrow(workspace, tmp_path):
    events = [_spread_event("claude-hook", f"2026-08-2{i}T10:00:00Z", f"task-{i}") for i in range(5)]
    _, spread = _spread(workspace, tmp_path, events)
    assert spread["narrow"] is False
    assert len(spread["days"]) == 5


def test_no_events_yields_no_spread(workspace, tmp_path):
    """A contract with only committed instances has no runtime shape to report.

    A zeroed spread would read as "measured, and narrow" for something never measured at
    all -- the distinction this whole check exists to keep.
    """
    _write(workspace / "schemas/note.example.json",
           {"schema_version": "note/v1", "alpha": "a", "beta": "b"})
    result, _ = _spread(workspace, tmp_path, [])
    finding = next(f for f in result["findings"] if f["contract"] == "note")
    assert finding["concentration"] is None


def test_spread_is_an_instrument_and_does_not_change_the_state(workspace, tmp_path):
    """Narrow must not silently demote `produced`.

    A reader decides what a narrow producer means, exactly as with `cannot-determine`.
    """
    event = _spread_event("hybrid-dispatch", "2026-08-29T10:00:00Z", "EX-1")
    event["payload"] = {"schema_version": "note/v1", "alpha": "a", "beta": "b"}
    result, spread = _spread(workspace, tmp_path, [event])
    finding = next(f for f in result["findings"] if f["contract"] == "note")
    assert spread["narrow"] is True
    assert finding["concentration"]["narrow"] is True
    assert finding["state"] == "produced"


# --------------------------------------------------------------------------- #
# The catalog itself
# --------------------------------------------------------------------------- #


def _produced_workspace(workspace, tmp_path):
    _write(workspace / "schemas/note.schema.json", _schema(token="note/v1"))
    _write(workspace / "_artifacts/scope/real.json",
           {"schema_version": "note/v1", "alpha": "a", "beta": "b"})
    _store(workspace, [{"metadata": {"colour": "red"}}])
    return _validation_source(tmp_path, VOCAB_SOURCE)


def test_query_reads_the_catalog_and_not_the_sources(workspace, tmp_path):
    before = _run(workspace, _produced_workspace(workspace, tmp_path))
    assert before["summary"]["produced"] == 2

    shutil.rmtree(workspace)
    shutil.rmtree(tmp_path / "auditctl")

    assert producers.query(_catalog(workspace)) == before


def test_the_catalog_is_private(workspace, tmp_path):
    _run(workspace, _produced_workspace(workspace, tmp_path))

    assert stat.S_IMODE(_catalog(workspace).stat().st_mode) == 0o600


@pytest.mark.parametrize("where", ["read_shard_events", "replace"])
def test_an_interrupted_build_keeps_the_good_catalog(workspace, tmp_path, monkeypatch, where):
    validation = _produced_workspace(workspace, tmp_path)
    _run(workspace, validation)
    good = _catalog(workspace).read_bytes()
    shard = workspace / "_artifacts/scope/audit/events.ndjson"
    shard.parent.mkdir(parents=True)
    shard.write_text("{}\n", encoding="utf-8")

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(producers.os if where == "replace" else producers, where, interrupt)

    with pytest.raises(KeyboardInterrupt):
        producers.build(workspace, _catalog(workspace), auditctl_source=validation)

    assert _catalog(workspace).read_bytes() == good
    assert list(_catalog(workspace).parent.iterdir()) == [_catalog(workspace)]


def _other_version(path):
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {producers.FORMAT_VERSION + 1}")
    conn.close()


def _truncated(path):
    path.write_bytes(path.read_bytes()[:100])


def _no_meta(path):
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM meta")
    conn.commit()
    conn.close()


@pytest.mark.parametrize("damage,message", [
    (Path.unlink, "no catalog"),
    (_other_version, "format version"),
    (lambda path: path.write_bytes(b""), "format version 0"),
    (lambda path: path.write_bytes(b"not a database" * 100), "not a catalog"),
    (_truncated, "not a catalog"),
    (_no_meta, "incomplete"),
])
def test_an_unusable_catalog_is_exit_2_not_an_answer(
        workspace, tmp_path, capsys, damage, message):
    _run(workspace, _produced_workspace(workspace, tmp_path))
    damage(_catalog(workspace))

    code = producers.main(["query", "--catalog", str(_catalog(workspace))])

    captured = capsys.readouterr()
    assert code == 2
    assert message in captured.err
    assert captured.out == ""


def _mixed_workspace(workspace, tmp_path):
    """One produced, one examples-only and one no-instance schema, and a vocabulary."""
    for name in ("made", "shown", "absent"):
        _write(workspace / f"schemas/{name}.schema.json", _schema(token=f"{name}/v1"))
    _write(workspace / "_artifacts/scope/real.json",
           {"schema_version": "made/v1", "alpha": "a", "beta": "b"})
    _write(workspace / "schemas/shown.example.json",
           {"schema_version": "shown/v1", "alpha": "a", "beta": "b"})
    return _validation_source(tmp_path, VOCAB_SOURCE)


@pytest.fixture()
def damage_sources(workspace):
    """Damage a source and remove it afterwards, pass or fail.

    pytest keeps temp directories. With TMPDIR below a scanned tree, a leftover would
    make every later build there report cannot-determine.
    """
    made = []

    def damage(how):
        made.append(how(workspace))
        return made[-1]

    yield damage
    for path in made:
        path.unlink(missing_ok=True)


def _corrupt_store(workspace):
    path = workspace / ".auditctl" / "auditctl.db"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a database" * 100)
    return path


def _binary_shard(workspace):
    path = workspace / "_artifacts/scope/audit/events.ndjson"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe\n")
    return path


def _dangling_json(workspace):
    path = workspace / "_artifacts/scope/gone.json"
    path.symlink_to(workspace / "nowhere")
    return path


@pytest.mark.parametrize("how", [_corrupt_store, _binary_shard, _dangling_json])
def test_an_unreadable_source_withholds_negative_answers(
        workspace, tmp_path, damage_sources, how):
    validation = _mixed_workspace(workspace, tmp_path)
    source = damage_sources(how)
    in_events = how is not _dangling_json  # vocabularies are looked for in events only

    result = _run(workspace, validation)

    assert _state(result, "made") == "produced"
    for name in ("shown", "absent"):
        finding = next(f for f in result["findings"] if f["contract"] == name)
        assert finding["state"] == "cannot-determine"
        assert finding["reason"].startswith("1 source(s) could not be read")
    assert _state(result, "COLOURS") == ("cannot-determine" if in_events else "no-instance")
    corpus = result["corpus"]
    assert (corpus["unreadable_event_sources"], corpus["unreadable_json_files"]) == (
        (1, 0) if in_events else (0, 1))
    assert any(str(source) in error for error in result["probe_errors"])


def test_unobserved_tokens_are_qualified_when_events_were_not_read(
        workspace, tmp_path, damage_sources):
    validation = _validation_source(tmp_path, VOCAB_SOURCE)
    _store(workspace / "one", [{"metadata": {"colour": "red"}}])
    whole = producers.render(_run(workspace, validation))
    damage_sources(_corrupt_store)

    result = _run(workspace, validation)

    finding = next(f for f in result["findings"] if f["contract"] == "COLOURS")
    assert (finding["state"], finding["unobserved"], finding["unread_sources"]) == (
        "produced", ["blue"], 1)
    assert "never observed: blue" in whole
    report = producers.render(result)
    assert "not seen in the sources that were read (1 unreadable): blue" in report
    assert "never observed" not in report


def test_a_store_without_the_table_was_read_and_holds_no_events(workspace, tmp_path):
    validation = _mixed_workspace(workspace, tmp_path)
    store = workspace / ".auditctl" / "auditctl.db"
    store.parent.mkdir(parents=True)
    conn = sqlite3.connect(store)
    conn.execute("CREATE TABLE other (x)")
    conn.close()

    result = _run(workspace, validation)

    assert _state(result, "absent") == "no-instance"
    assert _state(result, "shown") == "examples-only"
    assert result["corpus"]["stores_without_events"] == [str(store)]
    assert result["corpus"]["unreadable_event_sources"] == 0
    assert not any(str(store) in error for error in result["probe_errors"])


def test_unparsed_lines_and_files_are_counted_and_change_no_state(workspace, tmp_path, capsys):
    validation = _mixed_workspace(workspace, tmp_path)
    shard = workspace / "_artifacts/scope/audit/events.ndjson"
    shard.parent.mkdir(parents=True)
    huge, deep = '{"a": ' + "9" * 5000 + "}", "[" * 200000 + "]" * 200000
    # A U+2028 inside a string is part of its line.
    shard.write_text('{"type": "x", "summary": "a\u2028b"}\n{torn\n[1]\n\n'
                     f"{huge}\n{deep}\n", encoding="utf-8")
    _store(workspace, [{}])
    conn = sqlite3.connect(workspace / ".auditctl/auditctl.db")
    conn.execute("UPDATE audit_event SET metadata = ?, refs = ?", (huge, deep))
    conn.execute("UPDATE audit_event SET summary = '[free text'")
    conn.commit()
    conn.close()
    (workspace / "_artifacts/scope/bad.json").write_text("{", encoding="utf-8")
    (workspace / "_artifacts/scope/utf16.json").write_text("{}", encoding="utf-16")
    (workspace / "_artifacts/scope/huge.json").write_text(huge, encoding="utf-8")
    (workspace / "_artifacts/scope/deep.json").write_text(deep, encoding="utf-8")
    (workspace / "_artifacts/scope/folder.json").mkdir()

    assert _main(workspace, validation) == 0

    assert ("0 unreadable store(s)/shard(s), 0 unreadable JSON file(s), "
            "0 audit store(s) without events; unparsed: 4 shard line(s), "
            "2 store column(s), 4 JSON file(s)") in capsys.readouterr().out
    result = producers.query(_catalog(workspace))
    assert result["event_types"]["observed"]["x"] == 1
    assert _state(result, "absent") == "no-instance"


def test_a_store_path_with_uri_characters_is_still_only_read(workspace, tmp_path):
    odd = workspace / "a#b?c"
    _store(odd, [{"metadata": {"colour": "red"}}])

    result = _run(workspace, _validation_source(tmp_path, VOCAB_SOURCE))

    assert _state(result, "COLOURS") == "produced"
    assert sorted(p.name for p in workspace.iterdir()) == ["a#b?c", "schemas"]


def test_more_than_five_loci_are_condensed(workspace, tmp_path):
    _write(workspace / "schemas/note.schema.json", _schema(token="note/v1"))
    for index in range(7):
        _write(workspace / f"_artifacts/scope/{index}.json",
               {"schema_version": "note/v1", "alpha": "a", "beta": "b"})

    result = _run(workspace, _validation_source(tmp_path, EMPTY_VALIDATION))

    finding = next(f for f in result["findings"] if f["contract"] == "note")
    assert finding["tiers"] == {"artifact": 7}
    assert len(finding["instances"]) == 6
    assert finding["instances"][-1]["locus"] == "... and 2 more loci"


# --------------------------------------------------------------------------- #
# Matching and source rules
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("document,state", [
    ({"alpha": "a", "beta": "b"}, "produced"),
    ({"alpha": 1, "beta": "b"}, "no-instance"),
    ({"alpha": "a", "beta": "b", "gamma": "g"}, "no-instance"),
    ({"alpha": "a"}, "no-instance"),
], ids=["matches", "wrong-type", "extra-key", "missing-key"])
def test_structural_matching(workspace, tmp_path, document, state):
    _write(workspace / "schemas/shape.schema.json", _schema())
    _write(workspace / "_artifacts/scope/doc.json", document)

    result = _run(workspace, _validation_source(tmp_path, VOCAB_SOURCE))

    finding = next(f for f in result["findings"] if f["contract"] == "shape")
    assert finding["state"] == state
    assert [i["via"] for i in finding["instances"]] == (
        ["structural"] if state == "produced" else [])


def test_a_schema_id_match_and_a_nested_event_document(workspace, tmp_path):
    _write(workspace / "schemas/named.schema.json",
           {**_schema(token="named/v1"), "$id": "urn:named"})
    _write(workspace / "_artifacts/scope/doc.json", {"$schema": "urn:named"})
    _write(workspace / "schemas/deep.schema.json", _schema(token="deep/v1"))
    _store(workspace, [{"metadata": {"inner": {"schema_version": "deep/v1"}}}])

    result = _run(workspace, _validation_source(tmp_path, VOCAB_SOURCE))

    named = next(f for f in result["findings"] if f["contract"] == "named")
    assert [i["via"] for i in named["instances"]] == ["$id"]
    assert _state(result, "deep") == "produced"


def test_where_instances_and_contracts_are_looked_for(workspace, tmp_path):
    """Sibling stores, _projects, --root and other contract directories, not SKIP_DIRS."""
    for name in ("sibling", "project", "extra", "skipped"):
        _write(workspace / f"schemas/{name}.schema.json", _schema(token=f"{name}/v1"))
    _write(workspace / "other/found.schema.json", _schema(token="found/v1"))
    (workspace / "model").mkdir()
    (workspace / "model/extra.schema.json").symlink_to(workspace / "schemas/extra.schema.json")

    def instance(path, name):
        _write(path, {"schema_version": f"{name}/v1", "alpha": "a", "beta": "b"})

    _store(tmp_path / "neighbour", [{"metadata": {"schema_version": "sibling/v1"}}])
    project = tmp_path / "_projects/one"
    _write(project / "project.context.json", {})
    instance(project / "_artifacts/p.json", "project")
    instance(tmp_path / "elsewhere/_artifacts/e.json", "extra")
    instance(workspace / "node_modules/_artifacts/n.json", "skipped")
    validation = _validation_source(tmp_path, VOCAB_SOURCE)
    catalog = str(_catalog(workspace))

    assert producers.main(["build", "--workspace", str(workspace), "--catalog", catalog,
                           "--auditctl-source", str(validation),
                           "--root", str(tmp_path / "elsewhere")]) == 0
    result = producers.query(catalog)

    states = [(f["contract"], f["state"]) for f in result["findings"]
              if f["family"] == "schema"]
    # Worst state first, then by name; the symlinked schema is one contract.
    assert states == [
        ("found", "no-instance"), ("skipped", "no-instance"),
        ("extra", "produced"), ("project", "produced"), ("sibling", "produced"),
    ]


def test_a_committed_instance_is_not_a_producer(workspace, tmp_path, monkeypatch):
    # Forced: a TMPDIR below _artifacts/ would otherwise decide the tier.
    monkeypatch.setattr(producers, "locus_tier", lambda _path: "committed")
    _write(workspace / "schemas/note.schema.json", _schema(token="note/v1"))
    _write(workspace / "data/c.json", {"schema_version": "note/v1", "alpha": "a", "beta": "b"})

    result = _run(workspace, _validation_source(tmp_path, VOCAB_SOURCE))

    assert _state(result, "note") == "examples-only"


def test_a_root_that_is_not_a_directory_is_a_usage_error(workspace, capsys):
    catalog = _catalog(workspace)

    assert producers.main(["build", "--workspace", str(workspace), "--catalog", str(catalog),
                           "--root", str(workspace / "typo")]) == 2
    assert "--root is not a directory" in capsys.readouterr().err
    assert not catalog.exists()


def test_a_path_that_is_not_utf8_does_not_break_the_report(
        workspace, tmp_path, damage_sources, capsys):
    def odd_name(root):
        path = root / "_artifacts" / os.fsdecode(b"\xff.json")
        path.parent.mkdir()
        path.symlink_to(root / "nowhere")
        return path

    damage_sources(odd_name)

    assert _main(workspace, _validation_source(tmp_path, VOCAB_SOURCE)) == 0
    assert "\\udcff.json" in capsys.readouterr().out


def test_an_unexpected_failure_is_not_a_fail_on_hit(workspace, tmp_path, monkeypatch, capsys):
    validation = _validation_source(tmp_path, VOCAB_SOURCE)
    _main(workspace, validation)

    def explode(_result):
        raise RuntimeError("boom")

    monkeypatch.setattr(producers, "render", explode)

    assert producers.main(["query", "--catalog", str(_catalog(workspace)),
                           "--fail-on", "no-instance"]) == 2
    assert "boom" in capsys.readouterr().err


def test_a_relative_state_home_is_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", "state")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert producers.default_catalog() == tmp_path / ".local/state/agentops/producer-catalog.sqlite"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_a_directory_that_cannot_be_searched_does_not_stop_the_build(workspace, tmp_path):
    validation = _validation_source(tmp_path, EMPTY_VALIDATION)
    closed = workspace / "_artifacts" / "s"
    _write(closed / "x.json", {})
    closed.chmod(0o400)
    try:
        assert _main(workspace, validation) == 0
    finally:
        closed.chmod(0o755)
