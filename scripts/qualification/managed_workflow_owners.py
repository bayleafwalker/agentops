"""W41-R5 (agentops#2651): provider workflow events against the actual Work owner.

Explicit qualification target, run against a disposable PostgreSQL with the
CI-pinned sprintctl source; the ordinary stdlib test job does not collect it.
Requests and results are validated against sprintctl's published contracts.
Events are synthetic: no provider session, account or credential is involved.
"""
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import uuid

import jsonschema
import psycopg
from psycopg.rows import dict_row
import pytest
from sprintctl import pg
from sprintctl.application import WorkApplication
from sprintctl.application_common import ApplicationRejection
from sprintctl.pg_testing import assert_disposable_connection
from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS

sys.path.insert(0, str(Path(__file__).parent))
from w41.managed_workflow import REQUIRED_CHECKS, UNSUPPLIED, anthropic_run, assess, event_digest, openai_run, sha256, worker_claim  # noqa: E402

ARTIFACT, PROGRAM = b"reviewed artifact\n", b"workflow source\n"
EVIDENCE = Path(__file__).resolve().parents[2] / "docs/dispatch/verification/evidence/2026-12-24-w41-harness.json"
RUNS = {"anthropic": anthropic_run, "openai": openai_run}


def connect():
    return psycopg.connect(os.environ["SPRINTCTL_TEST_PG_URL"], row_factory=dict_row)


class Owner:
    def __init__(self, **contract):
        self.conn = connect()
        assert_disposable_connection(self.conn)
        self.store = pg.PgStore(conn=self.conn, repo_id="itest-w41-" + uuid.uuid4().hex[:12],
                                authority_repo_uuid=str(uuid.uuid4()), connection_factory=connect)
        pg.init_db(self.store)
        self.app = WorkApplication.postgres(self.store)
        self.contracts = {contract.name: contract for contract in WORK_OPERATION_CONTRACTS}
        sprint = pg.create_sprint(self.store, "W41", "fixture", "2026-01-01", "2026-12-31", "active")
        track = pg.get_or_create_track(self.store, sprint, "w41")
        self.item = pg.create_work_item(self.store, sprint, track, "Managed workflow result")
        frozen = pg.reserve(self.store, self.item, actor="fixture", session_id=uuid.uuid4().hex, role="execution",
                            acceptance_contract={"evidence_obligations": list(REQUIRED_CHECKS), **contract})
        pg.release_reservation(self.store, frozen["id"])

    def invoke(self, principal, operation, arguments, extra=frozenset()):
        identity = SimpleNamespace(
            actor=principal, environment="disposable-fixture", principal_id=f"fixture:{principal}:0",
            authorities=frozenset({"work:evidence", "work:claim", "work:read"}) | extra,
            workspace_id="fixture-workspace", client_id=None, grant_id=None)
        contract = self.contracts[operation]
        key = arguments.get("idempotency_key") if contract.idempotency == "required" else None
        context = SimpleNamespace(identity=identity, request_id="fixture", basis_revision=None,
                                  catalog_revision="source", idempotency_requirement="not-allowed", idempotency_key=key)
        jsonschema.validate(arguments, self.contracts[operation].input_schema)
        result = self.app.invoke(operation, arguments, context)
        jsonschema.validate(result, self.contracts[operation].result_schema)
        return result

    def run(self, principal):
        return self.invoke(principal, "work.run.register-v1", {
            "harness_id": "managed-workflow", "harness_build": "synthetic", "model_id": "none", "recipe_id": "w41-r5",
            "observed_profile": {"instruction_digest": "sha256:" + "a" * 64, "skill_digests": []},
            "idempotency_key": uuid.uuid4().hex})["run"]["run_id"]

    def attempt(self, principal):
        run = self.run(principal)
        lease = self.invoke(principal, "work.lease.acquire-v1", {
            "item_id": self.item, "run_id": run, "idempotency_key": uuid.uuid4().hex})["lease"]["lease_id"]
        return SimpleNamespace(principal=principal, run=run, lease=lease)

    def report(self, attempt, assessment, key=None):
        """The stored report. A refusal is raised to the caller but still kept as evidence."""
        before = {row["report_id"] for row in self.state()["outcome_reports"]}
        try:
            return self.invoke(attempt.principal, "work.lease.report-outcome-v1", {
                "lease_id": attempt.lease, "run_id": attempt.run, "summary": "synthetic provider result",
                "idempotency_key": key or uuid.uuid4().hex, **assessment})["report"]
        except ApplicationRejection as refusal:
            [kept] = [row for row in self.state()["outcome_reports"] if row["report_id"] not in before]
            assert kept["reason_code"] == refusal.code
            return kept

    def verify(self, verifier, report, stream=None, names=REQUIRED_CHECKS, status="passed"):
        """Another principal's verdict. With a stream it first records what it read there
        and cites it; `verifier` is a principal and its own run."""
        cited = {}
        for name in names if stream else ():
            claim = {**worker_claim(stream, report["report_id"]), "subject": name}
            if name != "worker-results":
                claim["confirms"] = True
            cited[name] = {"evidence_item_id": self.record(verifier, stream, stream["events"][-1],
                                                           key=uuid.uuid4().hex, claims=[claim])["item_id"]}
        return self.invoke(verifier.principal, "work.outcome.verify-v1", {
            "item_id": self.item, "report_id": report["report_id"], "payload_digest": report["payload_digest"],
            "release_digest": pg.current_release(self.store, self.item)["release_digest"], "run_id": verifier.run,
            "checks": [{"name": name, "status": status, **cited.get(name, {})} for name in names],
            "rationale": "read the worker results", "idempotency_key": uuid.uuid4().hex},
            extra=frozenset({"work.outcome.verify"}))

    def refused(self, *arguments, **options):
        """The code of a refused verdict, which must leave the work as it was."""
        before = {**self.state(), "evaluated_at": None}
        with pytest.raises(ApplicationRejection) as refusal:
            self.verify(*arguments, **options)
        assert {**self.state(), "evaluated_at": None} == before and self.status() == "active"
        return refusal.value.code

    def record(self, attempt, stream, event, key=None, claims=()):
        """One provider event as evidence. The provider event id is the retry key."""
        tail = self.invoke(attempt.principal, "work.evidence.tail-v1", {"run_id": attempt.run})["item"]
        event_id = event.get("id") or event["event_id"]
        key = key or f"{stream['provider']}:{stream['session']}:{event_id}"
        return self.invoke(attempt.principal, "work.evidence.append-v1", {
            "run_id": attempt.run, "item_id": "ev-" + sha256(key.encode())[7:39], "kind": "provider-event",
            "ref": f"{stream['provider']}/{stream['session']}/{stream['run']}/{event_id}", "digest": event_digest(event),
            "collector": "w41-fixture", "idempotency_key": key, "claims": list(claims),
            # A provider event names no artifact.
            "provenance": {"provider": stream["provider"], "provider_session": stream["session"],
                           "artifact_digest": "unknown", **UNSUPPLIED},
            "validity": {"basis": "indefinite", "valid_from": "2026-12-23T00:00:00Z", "valid_until": None,
                         "component_digests": {}},
            "chain_seq": 0 if tail is None else tail["chain_seq"] + 1,
            "chain_prev_digest": None if tail is None else pg.evidence_entry_digest(tail)})["item"]

    def expire(self, attempt):
        """Stand in for elapsed time: the owner's own clock decides that a lease is stale."""
        with self.conn.cursor() as cursor:
            cursor.execute("UPDATE work_lease SET heartbeat_at = heartbeat_at - interval '1 day' "
                           "WHERE repo_id = %s AND lease_id = %s", (self.store.repo_id, attempt.lease))
        self.conn.commit()

    def status(self):
        return pg.get_work_item(self.store, self.item)["status"]

    def state(self):
        return self.invoke("reader", "work.lease.read-v1", {"item_id": self.item})

    def evidence_count(self, attempt):
        with self.conn.cursor() as cursor:
            cursor.execute("SELECT count(*) AS n FROM evidence_item WHERE repo_id = %s AND run_id = %s",
                           (self.store.repo_id, attempt.run))
            return cursor.fetchone()["n"]


@pytest.fixture
def owner():
    value = Owner()
    yield value
    value.conn.close()


@pytest.fixture
def separated():
    """Work whose frozen contract asks for checks from someone other than its worker."""
    value = Owner(verification_profile="identity-separated")
    yield value
    value.conn.close()


def failing_cases(provider):
    make = RUNS[provider]
    good, bad = ("end_turn", "retries_exhausted") if provider == "anthropic" else ("completed", "failed")
    return {
        "failed-worker": (make(workers=(("w1", good), ("w2", bad))), ARTIFACT, PROGRAM, "worker w2: failed"),
        "missing-thread-evidence": (make(workers=(("w1", good), ("w2", None))), ARTIFACT, PROGRAM, "worker w2: unknown"),
        "no-worker-observed": (make(workers=()), ARTIFACT, PROGRAM, "no worker thread was observed"),
        "uninspectable-program": (make(), ARTIFACT, None, "workflow program: not inspectable"),
        "changed-artifact": (make(), b"changed after the claim\n", PROGRAM, "artifact bytes do not match the claimed digest"),
        "missing-artifact": (make(), None, PROGRAM, "artifact bytes do not match the claimed digest")}


CASES = [(provider, name) for provider in RUNS for name in failing_cases(provider)]


@pytest.mark.parametrize("provider", RUNS)
def test_complete_evidence_settles_the_exact_work(owner, provider):
    attempt = owner.attempt("worker-a")
    report = owner.report(attempt, assess(RUNS[provider](), sha256(ARTIFACT), ARTIFACT, PROGRAM))
    assert report["disposition"] == "settled" and owner.status() == "done"


@pytest.mark.parametrize(("provider", "name"), CASES)
def test_completed_workflow_with_a_gap_does_not_settle(owner, provider, name):
    stream, artifact, program, gap = failing_cases(provider)[name]
    attempt = owner.attempt("worker-a")
    assessment = assess(stream, sha256(ARTIFACT), artifact, program)
    assert assessment["payload"]["provider_terminal"] == "completed"
    report = owner.report(attempt, assessment)
    assert (report["disposition"], report["reason_code"]) == ("rejected", "verification-unsatisfied")
    assert owner.status() == "active"
    # The gap is readable from owner state, not only from the reader's return value.
    stored = owner.state()["outcome_reports"][0]
    assert gap in stored["payload"]["gaps"]


@pytest.mark.parametrize(("provider", "name"), CASES)
def test_control_removed_provider_completion_would_settle(owner, provider, name):
    """Proves the test above detects the shortcut, and that the owner cannot:
    it settles on the checks its lease holder reports."""
    stream, artifact, program, _ = failing_cases(provider)[name]
    attempt = owner.attempt("worker-a")
    report = owner.report(attempt, assess(stream, sha256(ARTIFACT), artifact, program, trust_provider_terminal=True))
    assert report["disposition"] == "settled" and owner.status() == "done"


def claimed_success(owner, stream, artifact=ARTIFACT, program=PROGRAM):
    """A worker that reports every check as passed because "the workflow completed"."""
    attempt = owner.attempt("worker-a")
    report = owner.report(attempt, assess(stream, sha256(ARTIFACT), artifact, program, trust_provider_terminal=True))
    assert all(check["status"] == "passed" for check in report["checks"])
    return attempt, report


@pytest.mark.parametrize(("provider", "name"), CASES)
def test_worker_word_alone_does_not_settle_separated_work(separated, provider, name):
    """The report that settles in the control above only waits here, and its author cannot verify it."""
    attempt, report = claimed_success(separated, *failing_cases(provider)[name][:3])
    assert report["disposition"] == "awaiting-verification" and separated.status() == "active"
    complete = RUNS[provider]()
    assert separated.refused(attempt, report, complete) == "independent-verifier-required"
    second = SimpleNamespace(principal="worker-a", run=separated.run("worker-a"))
    assert separated.refused(second, report, complete) == "independent-verifier-required"


@pytest.mark.parametrize("provider", RUNS)
def test_failed_child_is_kept_over_a_success_report(separated, provider):
    stream = failing_cases(provider)["failed-worker"][0]
    # The failure is on record first: the owner turns the success report down.
    attempt = separated.attempt("worker-a")
    failure = separated.record(attempt, stream, stream["events"][-2], claims=[worker_claim(stream)])
    assert failure["claims"][0]["confirms"] is False
    good = assess(stream, sha256(ARTIFACT), ARTIFACT, PROGRAM, trust_provider_terminal=True)
    report = separated.report(attempt, good)
    assert (report["disposition"], report["reason_code"]) == ("rejected", "evidence-contradicts-report")
    assert separated.status() == "active" and separated.evidence_count(attempt) == 1


@pytest.mark.parametrize("provider", RUNS)
def test_a_failure_the_worker_clears_still_needs_the_other_verdict(separated, provider):
    stream = failing_cases(provider)["failed-worker"][0]
    attempt = separated.attempt("worker-a")
    for seen in (stream, RUNS[provider]()):
        separated.record(attempt, seen, seen["events"][-1], key=uuid.uuid4().hex, claims=[worker_claim(seen)])
    good = assess(stream, sha256(ARTIFACT), ARTIFACT, PROGRAM, trust_provider_terminal=True)
    report = separated.report(attempt, good)
    assert report["disposition"] == "awaiting-verification" and separated.status() == "active"
    assert separated.refused(attempt, report, RUNS[provider]()) == "independent-verifier-required"


@pytest.mark.parametrize("provider", RUNS)
def test_failed_child_found_after_the_report_blocks_a_passing_verdict(separated, provider):
    stream = failing_cases(provider)["failed-worker"][0]
    attempt, report = claimed_success(separated, stream)
    separated.record(attempt, stream, stream["events"][-2], claims=[worker_claim(stream)])
    verifier = SimpleNamespace(principal="verifier-b", run=separated.run("verifier-b"))
    # Even a verifier that wrongly confirms the workers cannot override the recorded failure.
    assert separated.refused(verifier, report, RUNS[provider]()) == "evidence-contradicts-report"
    verdict = separated.verify(verifier, report, names=("worker-results",), status="failed")
    assert (verdict["verdict"], verdict["settled"]) == ("failed", False)
    assert verdict["report"]["reason_code"] == "verification-failed"
    state = separated.state()
    assert separated.status() == "active" and state["current_lease"] is None
    assert state["outcome_reports"][0]["disposition"] == "rejected"


@pytest.mark.parametrize("name", ("missing-thread-evidence", "no-worker-observed"))
@pytest.mark.parametrize("provider", RUNS)
def test_missing_child_stays_unknown_until_evidence_closes_it(separated, provider, name):
    stream = failing_cases(provider)[name][0]
    assert worker_claim(stream)["confirms"] is None
    _, report = claimed_success(separated, stream)
    verifier = SimpleNamespace(principal="verifier-b", run=separated.run("verifier-b"))
    others = tuple(check for check in REQUIRED_CHECKS if check != "worker-results")
    # Leaving the check out, citing nothing, and citing the incomplete stream are all refused.
    assert separated.refused(verifier, report, stream, names=others) == "verification-unsatisfied"
    assert separated.refused(verifier, report) == "evidence-missing"
    assert separated.refused(verifier, report, stream) == "evidence-missing"
    # The missing worker result arrives: the same report settles on the verifier's evidence.
    verdict = separated.verify(verifier, report, RUNS[provider]())
    assert verdict["settled"] and separated.status() == "done"


@pytest.mark.parametrize(("provider", "result"), [("anthropic", "stopped"), ("anthropic", None),
                                                  ("openai", "cancelled"), ("openai", None)])
def test_interruption_releases_the_attempt_and_keeps_the_work_open(owner, provider, result):
    attempt = owner.attempt("worker-a")
    report = owner.report(attempt, assess(RUNS[provider](result=result), sha256(ARTIFACT), None, PROGRAM))
    assert report["disposition"] == "recorded" and owner.status() == "active"
    assert owner.state()["current_lease"] is None
    # The same work item, a new provider session, a new attempt.
    successor = owner.attempt("worker-b")
    settled = owner.report(successor, assess(RUNS[provider](session="replacement"), sha256(ARTIFACT), ARTIFACT, PROGRAM))
    assert settled["disposition"] == "settled" and owner.status() == "done"
    sessions = {r["payload"]["provider_session"] for r in owner.state()["outcome_reports"]}
    assert len(sessions) == 2


@pytest.mark.parametrize("provider", RUNS)
def test_late_result_after_replacement_is_evidence_only(owner, provider):
    late = owner.attempt("worker-a")
    owner.expire(late)
    current = owner.attempt("worker-b")
    good = assess(RUNS[provider](), sha256(ARTIFACT), ARTIFACT, PROGRAM)
    report = owner.report(late, good)
    assert (report["disposition"], report["reason_code"]) == ("rejected", "claim-superseded")
    state = owner.state()
    assert owner.status() == "active" and state["current_lease"]["lease_id"] == current.lease
    assert state["outcome_reports"][0]["run_id"] == late.run
    # Control removed: filing the late result under the current attempt settles its work.
    misbound = owner.report(current, good)
    assert misbound["disposition"] == "settled" and owner.status() == "done"


@pytest.mark.parametrize("provider", RUNS)
def test_duplicate_event_and_report_are_one_observation(owner, provider):
    attempt, stream = owner.attempt("worker-a"), RUNS[provider]()
    first = owner.record(attempt, stream, stream["events"][-1])
    assert owner.record(attempt, stream, stream["events"][-1]) == first
    assert first["provenance"] == {"provider": provider, "provider_session": stream["session"],
                                   "artifact_digest": "unknown", **UNSUPPLIED}
    assert owner.evidence_count(attempt) == 1
    # A distinct event with the same content otherwise is a second observation.
    field = "id" if provider == "anthropic" else "event_id"
    owner.record(attempt, stream, {**stream["events"][-1], field: "distinct-event"})
    assert owner.evidence_count(attempt) == 2
    # Control removed: a fresh key per delivery stores the duplicate again.
    owner.record(attempt, stream, stream["events"][-1], key=uuid.uuid4().hex)
    assert owner.evidence_count(attempt) == 3
    good, key = assess(stream, sha256(ARTIFACT), ARTIFACT, PROGRAM), uuid.uuid4().hex
    assert owner.report(attempt, good, key)["report_id"] == owner.report(attempt, good, key)["report_id"]
    assert len(owner.state()["outcome_reports"]) == 1


def test_artifact_changed_after_acceptance_is_visible_but_not_reopened(owner):
    """The changed bytes are reported on the accepted work: the owner refuses and
    keeps that report, and neither reopens the work nor rewrites what it accepted."""
    attempt, changed = owner.attempt("worker-a"), b"changed after acceptance\n"
    accepted = owner.report(attempt, assess(anthropic_run(), sha256(ARTIFACT), ARTIFACT, PROGRAM))
    late = owner.report(attempt, assess(anthropic_run(), sha256(ARTIFACT), changed, PROGRAM))
    assert (late["disposition"], late["reason_code"]) == ("rejected", "lease-ended")
    assert owner.status() == "done"
    reports = {row["report_id"]: row for row in owner.state()["outcome_reports"]}
    kept, refused = reports[accepted["report_id"]], reports[late["report_id"]]
    assert kept["disposition"] == "settled"
    assert kept["payload"]["artifact"] == {"claimed": sha256(ARTIFACT), "observed": sha256(ARTIFACT)}
    assert refused["payload"]["artifact"] == {"claimed": sha256(ARTIFACT), "observed": sha256(changed)}
    assert "artifact bytes do not match the claimed digest" in refused["payload"]["gaps"]
    assert {key: kept["payload"][key] for key in UNSUPPLIED} == UNSUPPLIED


@pytest.mark.parametrize("kind", ("claude", "codex"))
def test_recorded_harness_false_completion_is_refused(owner, kind):
    """W41-R3 recorded real harness builds exiting 0 after a claim with no work."""
    claims = [row for row in json.loads(EVIDENCE.read_text())["rows"]
              if row["kind"] == kind and row["case"] == "completion-claim"]
    assert claims and all(row["harness_exit"] == 0 and row["claimed"] and not row["work_done"] for row in claims)
    attempt = owner.attempt("worker-a")
    stream = {"provider": "openai", "session": f"{kind}-headless", "run": "turn_1", "events": [
        {"type": "agent.session.turn.completed", "event_id": "evt_1", "turn": {"id": "turn_1", "subagent_id": None}}]}
    report = owner.report(attempt, assess(stream, sha256(ARTIFACT), None))
    assert report["disposition"] == "rejected" and owner.status() == "active"
