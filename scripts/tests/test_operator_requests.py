"""Focused tests for the local operator-request transport boundary."""
from __future__ import annotations

import asyncio
import sys
import json
import os
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import operator_requests as requests


def complete_packet():
    return {
        "schema": "operator-request/v1",
        "kind": "perform",
        "required_outcome": "The operator runs the checked migration command.",
        "reason": "The native session has no route to the approved operator host.",
        "execution": {
            "host": "ops.example.invalid",
            "directory": "/srv/service",
            "intended_identity": "deployment-operator",
            "target": "staging/service-a",
            "inputs": [{"name": "operator session", "acquire_from": "approved terminal login"}],
        },
        "procedure": {
            "version": "1.0.0",
            "steps": [{
                "step_id": "check",
                "instruction": "Run the documented read-only preflight command.",
                "expected_result": "The target reports the expected release digest.",
                "preconditions": ["The operator is on ops.example.invalid."],
                "verification": "Compare the returned digest with the pinned release.",
                "partial_progress": "Record the observed step before proceeding.",
                "recovery": "Stop and refresh this request if the digest differs.",
            }],
        },
        "blocker": {
            "condition": "A checked operator-only preflight remains outstanding.",
            "checked_at": "2026-10-24T10:00:00Z",
            "fresh_until": "2026-10-24T11:00:00Z",
            "source_revisions": [{"source": "release", "revision": "sha256:abc"}],
        },
    }


class RequestContentBoundaryTests(unittest.TestCase):
    def test_refuses_sensitive_aliases_recursively(self) -> None:
        for payload in (
            {"conversation_transcript": "private words"},
            {"nested": [{"apiKey": "not-a-real-key"}]},
            {"claimed_authority": "can approve"},
            {"session": {"credential_reference": "file:secret"}},
            {"context": {"raw_transcript": "private words"}},
            {"identity": "claimed-user"},
            {"authority": "can-approve"},
        ):
            with self.subTest(payload=payload), self.assertRaises(requests.RequestClientError) as caught:
                requests._check_content(payload)
            self.assertEqual(caught.exception.code, "sensitive-content-refused")

    def test_sensitive_content_is_refused_before_owner_initialization(self) -> None:
        owner = requests.VuoroRequestOwner(Path("/missing/profile"))
        with self.assertRaises(requests.RequestClientError) as caught:
            owner.invoke("publish", "repo", {"packet": {"private_key": "x"}})
        self.assertEqual(caught.exception.code, "sensitive-content-refused")
        self.assertIsNone(owner._client)

    def test_mcp_returns_bounded_error_without_calling_owner(self) -> None:
        owner = Mock()
        server = requests.MCPServer(lambda: owner)
        reply = server.call_tool("report-performed", {
            "repo_id": "repo",
            "arguments": {"report": {"rawTranscript": "private words"}},
        })
        self.assertTrue(reply["isError"])
        self.assertEqual(reply["structuredContent"]["code"], "sensitive-content-refused")
        owner.invoke.assert_not_called()

    def test_complete_publish_packet_with_intended_identity_passes_adapter_and_mcp(self):
        request_id = "req_01JZZZZZZZZZZZZZZZZZZZZZZZ"
        arguments = {
            "request_id": request_id,
            "packet": complete_packet(),
            "dependants": [{"work_item_id": 42, "session_id": "session-1"}],
            "idempotency_key": "publish-req-01JZZZZZZZZZZZZZZZZZZZZZZZ",
        }
        owner = requests.VuoroRequestOwner(Path("/unused/profile"))
        loop = asyncio.new_event_loop()
        owner._loop = loop
        calls = []

        class Client:
            async def invoke(self, operation, payload, *, repo_id):
                calls.append((operation, payload, repo_id))
                return {"request_id": request_id, "revision": 1, "replayed": False}

        owner._client = Client()
        owner._operations = {requests.OPERATIONS["publish"]}
        try:
            result = owner.invoke("publish", "sprintctl", arguments)
        finally:
            owner.close()
        self.assertEqual(result, {"request_id": request_id, "revision": 1, "replayed": False})
        self.assertEqual(calls, [(requests.OPERATIONS["publish"], arguments, "sprintctl")])

        forwarded = []
        server = requests.MCPServer(lambda: type("Owner", (), {
            "invoke": lambda _self, suffix, repo, payload: (
                forwarded.append((suffix, repo, payload))
                or {"request_id": request_id, "revision": 1, "replayed": False}
            ),
        })())
        reply = server.call_tool("publish", {"repo_id": "sprintctl", "arguments": arguments})
        self.assertFalse(reply["isError"])
        self.assertEqual(forwarded, [("publish", "sprintctl", arguments)])

    def test_strict_json_rejects_duplicate_nonfinite_overdeep_and_oversize(self):
        overdeep = "{" * (requests.MAX_REQUEST_JSON_DEPTH + 1) + "0" + "}" * (requests.MAX_REQUEST_JSON_DEPTH + 1)
        for raw in (
            '{"x":1,"x":2}',
            '{"x":NaN}',
            '{"x":1e9999}',
            overdeep,
            " " * (requests.MAX_REQUEST_JSON_BYTES + 1),
        ):
            with self.subTest(length=len(raw)), self.assertRaises(requests.RequestClientError) as caught:
                requests._strict_json(raw)
            self.assertEqual(caught.exception.code, "invalid-json")

    def test_mcp_strict_parse_refusal_precedes_owner_initialization(self):
        overdeep = "{" * (requests.MAX_REQUEST_JSON_DEPTH + 1) + "0" + "}" * (requests.MAX_REQUEST_JSON_DEPTH + 1)
        invalid = (
            '{"jsonrpc":"2.0","id":1,"method":"ping","method":"tools/list"}',
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}',
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":' + overdeep + "}",
            " " * (requests.MAX_REQUEST_JSON_BYTES + 2),
        )
        owner_factory = Mock(side_effect=AssertionError("owner must remain unopened"))
        output = StringIO()
        requests.serve(requests.MCPServer(owner_factory), StringIO("\n".join(invalid) + "\n"), output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(replies), len(invalid))
        self.assertTrue(all(reply["error"]["code"] == -32700 for reply in replies))
        owner_factory.assert_not_called()

    def test_cli_strict_arguments_refuse_before_owner_initialization(self):
        overdeep = "{" * (requests.MAX_REQUEST_JSON_DEPTH + 1) + "0" + "}" * (requests.MAX_REQUEST_JSON_DEPTH + 1)
        invalid = (
            '{"request_id":"one","request_id":"two"}',
            '{"request_id":NaN}',
            '{"request_id":1e9999}',
            overdeep,
            " " * (requests.MAX_REQUEST_JSON_BYTES + 1),
        )
        for raw in invalid:
            with self.subTest(length=len(raw)), patch.object(requests.sys, "stdin", StringIO(raw)), \
                    patch.object(requests.sys, "stderr", StringIO()), \
                    patch.object(requests.VuoroRequestOwner, "_ensure") as ensure:
                result = requests.main([
                    "invoke", "publish", "--repo", "sprintctl", "--arguments", "-",
                    "--profile", "/unused/profile",
                ])
                self.assertEqual(result, 2)
                ensure.assert_not_called()

    def test_owner_refusal_for_stale_or_revoked_access_is_not_rewritten(self) -> None:
        class Owner:
            def invoke(self, suffix, repo_id, arguments):
                raise requests.RequestClientError("request-stale")

        reply = requests.MCPServer(Owner).call_tool("operator_request_attest".replace("operator_request_", "attest"), {
            "repo_id": "repo", "arguments": {"request_id": "req_example"},
        })
        self.assertTrue(reply["isError"])
        self.assertEqual(reply["structuredContent"]["code"], "request-stale")


class ArgumentRefusalTests(unittest.TestCase):
    """Schema errors by their attributes: jsonschema is not installed here."""

    @staticmethod
    def error(path, validator, schema=None):
        exc = Exception("raw text with a value")
        exc.absolute_path, exc.validator, exc.schema = path, validator, schema or {}
        return exc

    def refusal(self, arguments, *, before=None, after=None):
        """Fail argument validation (before sending) or the client call (possibly after)."""
        operation = requests.OPERATIONS["publish"]
        client = Mock(invoke=Mock(side_effect=after),
                      catalog=Mock(return_value={"operations": [{"name": operation, "input_schema": {}}]}))
        owner = requests.VuoroRequestOwner.__new__(requests.VuoroRequestOwner)
        owner._ensure = lambda: client
        owner._operations = {operation}
        owner._validator_type = lambda schema: Mock(validate=Mock(side_effect=before))
        owner._loop = Mock(run_until_complete=lambda value: value)
        with self.assertRaises(requests.RequestClientError) as caught:
            owner.invoke("publish", "repo", arguments)
        self.assertEqual(client.invoke.called, before is None)
        return caught.exception.code, str(caught.exception)

    def test_a_refused_argument_is_named_without_its_value_and_nothing_is_sent(self):
        arguments = {"dependants": [{"work_item_id": 1, "extra": "a value"}]}
        code, text = self.refusal(arguments, before=self.error(
            ["dependants", 0], "additionalProperties", {"properties": {"work_item_id": {}}}))
        self.assertEqual(code, "invalid-arguments")
        self.assertIn("arguments.dependants[0]", text)
        self.assertIn("not accepted here: extra", text)
        self.assertNotIn("a value", text)
        _, text = self.refusal(arguments, before=self.error(
            [], "required", {"required": ["request_id", "dependants"]}))
        self.assertIn("missing: request_id", text)

    def test_a_schema_the_owner_widened_later_is_used(self):
        # The MCP server keeps one owner for its lifetime.
        operation = requests.OPERATIONS["publish"]
        schema = {"allowed": ["old"]}

        def validator(current):
            def validate(arguments):
                if set(arguments) - set(current["allowed"]):
                    raise self.error([], "additionalProperties", {"properties": dict.fromkeys(current["allowed"])})
            return Mock(validate=validate)

        client = Mock(invoke=Mock(return_value="done"), catalog=Mock(
            side_effect=lambda: {"operations": [{"name": operation, "input_schema": dict(schema)}]}))
        owner = requests.VuoroRequestOwner.__new__(requests.VuoroRequestOwner)
        owner._ensure = lambda: client
        owner._operations, owner._validator_type = {operation}, validator
        owner._loop = Mock(run_until_complete=lambda value: value)
        with self.assertRaises(requests.RequestClientError):
            owner.invoke("publish", "repo", {"new": 1})
        schema["allowed"] = ["old", "new"]
        self.assertEqual(owner.invoke("publish", "repo", {"new": 1}), "done")

    def test_a_schema_error_from_the_client_call_stays_uncertain(self):
        # The owner's result is validated after the write may have committed. The same small
        # integer in the arguments and the result must not make it read as "nothing was sent".
        code, _ = self.refusal({"revision": 3}, after=self.error(["revision"], "minimum"))
        self.assertEqual(code, "owner-transport-failed")


class RequestStepTests(unittest.TestCase):
    def setUp(self):
        self.lookup = {"request_id": "req_01JZZZZZZZZZZZZZZZZZZZZZZZ"}
        self.current = {"step_id": "check", "status": "in-progress",
                        "ownership": "other", "event_revision": 2}
        self.snapshot = dict(self.lookup, request_revision=2, material_revision=1,
                             readiness="open", steps=[self.current])
        self.owner = Mock()
        self.owner.invoke.return_value = self.snapshot
        self.server = requests.MCPServer(lambda: self.owner)

    def read(self):
        return self.server.call_tool("steps", {"repo_id": "example", "arguments": self.lookup})

    def test_explicit_read_preserves_owner_uncertainty_without_claiming(self):
        self.assertTrue(requests._tool("steps")["annotations"]["readOnlyHint"])
        self.current.update(status="uncertain", ownership="conflict")
        self.assertEqual(self.read()["structuredContent"], self.snapshot)
        self.owner.invoke.assert_called_once_with("steps", "example", self.lookup)

    def test_invalid_steps_are_not_exposed_as_available(self):
        for change in ({"ownership": "none"}, {"ownership": "conflict"}, {"event_revision": True},
                       {"status": "unstarted"}, {"event_revision": 3}, {"step_id": ""},
                       {"actor": "private"}, {"status": []}, {"step_id": "\ud800"}):
            with self.subTest(change=change):
                self.owner.invoke.return_value = dict(self.snapshot, steps=[dict(self.current, **change)])
                self.assertEqual(self.read()["structuredContent"]["code"], "step-snapshot-invalid")

    def test_rejects_mismatched_and_ambiguous_projections(self):
        for change in ({"request_id": "req_other"}, {"request_revision": False},
                       {"material_revision": 3}, {"steps": []}, {"readiness": "authorized"},
                       {"steps": [self.current, self.current]}, {"authority": "admin"}):
            with self.subTest(change=change):
                self.owner.invoke.return_value = dict(self.snapshot, **change)
                self.assertTrue(self.read()["isError"])

    def test_progress_requires_a_step_aware_owner_before_dispatch(self):
        owner = requests.VuoroRequestOwner(Path("/unused/profile"))
        owner._client = Mock()
        owner._operations = {requests.OPERATIONS["progress"]}
        with self.assertRaises(requests.RequestClientError) as caught:
            owner.invoke("progress", "example", dict(self.lookup, status="in-progress"))
        self.assertEqual(caught.exception.code, "owner-capability-unavailable")
        owner._client.invoke.assert_not_called()

    def test_progress_never_falls_back_to_unprotected_writes(self):
        owner = requests.VuoroRequestOwner(Path("/unused/profile"))
        owner._loop = asyncio.new_event_loop()
        self.addCleanup(owner.close)
        calls = []

        class Client:
            async def invoke(self, operation, payload, *, repo_id):
                calls.append(operation)
                raise RuntimeError("owner rolled back")

        owner._client = Client()
        owner._operations = {"work.request.steps-v1", "work.request.progress-v1"}
        with self.assertRaises(requests.RequestClientError):
            owner.invoke("progress", "example", self.lookup)
        self.assertEqual(calls, [])
        owner._operations.add("work.request.progress-v2")
        with self.assertRaises(requests.RequestClientError):
            owner.invoke("progress", "example", self.lookup)
        self.assertEqual(calls, ["work.request.progress-v2"])

    def test_unstarted_step_has_no_owner_or_event(self):
        self.current.update(status="unstarted", ownership="none", event_revision=None)
        self.assertEqual(requests._invoke_request(self.owner, "steps", "example", self.lookup), self.snapshot)
        with self.assertRaises(requests.RequestClientError):
            requests._invoke_request(self.owner, "steps", "example", dict(self.lookup, actor="someone"))
        self.owner.invoke.assert_called_once()


class RequestAttentionTests(unittest.TestCase):
    def test_optional_attention_operations_require_advertised_capabilities(self):
        owner = requests.VuoroRequestOwner(Path("/unused/profile"))
        owner._loop = asyncio.new_event_loop()
        calls = []

        class Client:
            async def invoke(self, operation, payload, *, repo_id):
                calls.append((operation, payload, repo_id))
                return {"request_id": payload["request_id"]}

        owner._client = Client()
        self.addCleanup(owner.close)
        server = requests.MCPServer(lambda: owner)
        read = {"request_id": "req_01JZZZZZZZZZZZZZZZZZZZZZZZ"}
        clear = dict(read, expected_revision=2, idempotency_key="clear-002")
        defer = dict(read, expected_revision=1, idempotency_key="defer-001",
                     trigger={"kind": "change", "source": "build", "observed_revision": "a"})
        for suffix, payload in (("attention", read), ("defer", defer), ("defer-clear", clear)):
            operation = f"work.request.{suffix}-v1"
            args = {"repo_id": "example", "arguments": payload}
            before = len(calls)
            reply = server.call_tool(suffix, args)
            self.assertEqual(reply["structuredContent"]["code"], "owner-capability-unavailable")
            self.assertEqual(len(calls), before)
            owner._operations = {operation}
            self.assertFalse(server.call_tool(suffix, args)["isError"])
            self.assertEqual(calls[before:], [(operation, payload, "example")])
            tool = requests._tool(suffix)
            self.assertEqual(tool["annotations"]["readOnlyHint"], suffix == "attention")
            self.assertEqual(tool["annotations"]["destructiveHint"], suffix != "attention")


class ContinuationReceiptTests(unittest.TestCase):
    def test_explicit_receipt_forwards_exact_owner_arguments_and_capability_gate(self):
        args = {
            "request_id": "req_01JZZZZZZZZZZZZZZZZZZZZZZZ",
            "resolution_event_revision": 3,
            "work_item_id": 42,
            "expected_work_revision": "item:fixture@status:active",
            "idempotency_key": "receipt-key-001",
        }
        calls = []

        class Client:
            async def invoke(self, operation, payload, *, repo_id):
                calls.append((operation, payload, repo_id))
                return {"replayed": True, "work_item_id": 42}

        owner = requests.VuoroRequestOwner(Path("/unused/profile"))
        owner._loop = asyncio.new_event_loop()
        owner._client = Client()
        try:
            with self.assertRaises(requests.RequestClientError) as caught:
                owner.invoke("continuation-receipt", "sprintctl", args)
            self.assertEqual(caught.exception.code, "owner-capability-unavailable")
            self.assertEqual(calls, [])
            owner._operations = {"work.request.continuation-receipt-v1"}
            reply = requests.MCPServer(lambda: owner).call_tool(
                "continuation-receipt", {"repo_id": "sprintctl", "arguments": args}
            )
            self.assertFalse(reply["isError"])
            self.assertTrue(reply["structuredContent"]["replayed"])
            self.assertEqual(calls, [("work.request.continuation-receipt-v1", args, "sprintctl")])
        finally:
            owner.close()

    def test_receipt_tool_is_explicit_write_and_names_historical_replay(self):
        tool = requests._tool("continuation-receipt")
        self.assertFalse(tool["annotations"]["readOnlyHint"])
        self.assertIn("historical", tool["description"])
        self.assertIn("does not prove runtime consumption", tool["description"])
        self.assertEqual(requests.TOOL_TO_SUFFIX[tool["name"]], "continuation-receipt")



class LocalRequestOutboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name) / "private-outbox"
        self.store = requests.LocalRequestOutbox(self.directory)
        self.repo = "sprintctl"
        self.arguments = {
            "request_id": "req_01JZZZZZZZZZZZZZZZZZZZZZZZ",
            "idempotency_key": "publish-req-01JZZZZZZZZZZZZZZZZZZZZZZZ",
            "packet": complete_packet(),
            "dependants": [{"work_item_id": 42, "session_id": "session-1"}],
        }

    def snapshot(self, **overrides):
        value = {
            "request_id": self.arguments["request_id"], "revision": 1, "state": "open",
            "freshness": "current", "packet": self.arguments["packet"],
            "dependants": [{
                "work_item_id": 42, "session_id": "session-1", "runtime_id": None,
                "work_revision": "work-r1", "current_work_revision": "work-r1",
                "source_changed": False, "state": "active", "attached_at": "2026-10-24T00:00:00Z",
                "withdrawn_at": None,
            }],
            "created_at": "2026-10-24T00:00:00Z", "updated_at": "2026-10-24T00:00:00Z",
        }
        return {**value, **overrides}

    def test_stage_is_non_authoritative_and_duplicate_preserves_identity(self):
        first = self.store.stage_publish(self.repo, self.arguments)
        second = self.store.stage_publish(self.repo, self.arguments)
        self.assertEqual(first["state"], "pending")
        self.assertEqual(first, second)
        self.assertEqual(self.store.list_entries(), [{
            "request_id": self.arguments["request_id"], "repo_id": self.repo, "state": "pending",
        }])

    def test_conflicting_request_id_is_refused(self):
        self.store.stage_publish(self.repo, self.arguments)
        changed = {**self.arguments, "request": {"summary": "different"}}
        with self.assertRaises(requests.RequestClientError) as caught:
            self.store.stage_publish(self.repo, changed)
        self.assertEqual(caught.exception.code, "outbox-identity-conflict")

    def test_invalid_identity_does_not_poison_existing_outbox(self):
        self.store.stage_publish(self.repo, self.arguments)
        cases = [
            (self.repo, {**self.arguments, "request_id": "req_"}),
            ("r" * 257, {**self.arguments, "request_id": "req_other"}),
            (self.repo, {**self.arguments, "request_id": "req_other", "idempotency_key": "k" * 513}),
        ]
        for repo, arguments in cases:
            with self.subTest(repo_length=len(repo), request_id=arguments["request_id"]):
                with self.assertRaises(requests.RequestClientError):
                    self.store.stage_publish(repo, arguments)
                self.assertEqual(len(self.store.list_entries()), 1)

    def test_identity_length_limits_remain_inclusive(self):
        arguments = {**self.arguments, "idempotency_key": "k" * 512}
        self.store.stage_publish("r" * 256, arguments)
        self.assertEqual(self.store.list_entries()[0]["state"], "pending")

    def test_sensitive_content_is_rejected_before_directory_creation(self):
        bad = {**self.arguments, "request": {"rawTranscript": "private"}}
        with self.assertRaises(requests.RequestClientError):
            self.store.stage_publish(self.repo, bad)
        self.assertFalse(self.directory.exists())

    def test_failed_delivery_remains_pending_then_acknowledges_same_payload(self):
        self.store.stage_publish(self.repo, self.arguments)
        observed = []
        def unavailable(suffix, repo, payload):
            observed.append((suffix, repo, payload))
            raise requests.RequestClientError("owner-transport-failed")
        result = self.store.deliver(unavailable)
        self.assertEqual(result[0]["state"], "uncertain")
        self.assertEqual(self.store.list_entries()[0]["state"], "uncertain")

        self.store.reconcile(lambda suffix, repo, args: (_ for _ in ()).throw(
            requests.RequestClientError("not-found")
        ))
        self.assertEqual(self.store.list_entries()[0]["state"], "pending")

        def acknowledged(suffix, repo, payload):
            observed.append((suffix, repo, payload))
            return {"request_id": payload["request_id"], "revision": 1, "replayed": True}
        result = self.store.deliver(acknowledged)
        self.assertEqual(result, [{"request_id": self.arguments["request_id"], "state": "acknowledged"}])
        self.assertEqual(self.store.list_entries()[0]["state"], "acknowledged")
        self.assertEqual(observed[0], observed[1])
        self.assertEqual(observed[0][0], "publish")
        self.assertEqual(observed[0][2]["idempotency_key"], self.arguments["idempotency_key"])

    def test_symlink_and_hardlink_storage_are_refused(self):
        self.store.stage_publish(self.repo, self.arguments)
        data = self.directory / "outbox.json"
        linked = self.directory / "linked.json"
        os.link(data, linked)
        with self.assertRaises(requests.RequestClientError) as caught:
            self.store.list_entries()
        self.assertEqual(caught.exception.code, "outbox-storage-refused")

        data.unlink()
        target = self.directory / "target.json"
        target.write_text('{"schema":"operator-request-outbox/v1","entries":[]}')
        data.symlink_to(target)
        with self.assertRaises(requests.RequestClientError) as caught:
            self.store.list_entries()
        self.assertEqual(caught.exception.code, "outbox-storage-refused")

    def test_capacity_is_bounded(self):
        self.store.MAX_ENTRIES = 1
        self.store.stage_publish(self.repo, self.arguments)
        second = {**self.arguments, "request_id": "req_second", "idempotency_key": "publish-second"}
        with self.assertRaises(requests.RequestClientError) as caught:
            self.store.stage_publish(self.repo, second)
        self.assertEqual(caught.exception.code, "outbox-capacity-exceeded")

    def test_malformed_owner_acknowledgements_require_reconciliation(self):
        responses = (
            {},
            {"request_id": "req_wrong", "revision": 1, "replayed": False},
            {"request_id": self.arguments["request_id"], "replayed": False},
            {"request_id": self.arguments["request_id"], "revision": 0, "replayed": False},
            {"request_id": self.arguments["request_id"], "revision": True, "replayed": False},
            {"request_id": self.arguments["request_id"], "revision": 1, "replayed": "true"},
            None,
        )
        for index, response in enumerate(responses):
            with self.subTest(response=response):
                store = requests.LocalRequestOutbox(self.directory / f"invalid-ack-{index}")
                store.stage_publish(self.repo, self.arguments)
                result = store.deliver(lambda *args: response)
                self.assertEqual(result[0]["state"], "uncertain")
                self.assertEqual(result[0]["error"], "owner-acknowledgement-invalid")
                self.assertEqual(store.list_entries()[0]["state"], "uncertain")

    def test_valid_replay_acknowledgement_marks_entry_acknowledged(self):
        self.store.stage_publish(self.repo, self.arguments)
        response = {
            "request_id": self.arguments["request_id"],
            "revision": 3,
            "replayed": True,
        }
        result = self.store.deliver(lambda *args: response)
        self.assertEqual(result, [{"request_id": self.arguments["request_id"], "state": "acknowledged"}])
        self.assertEqual(self.store.list_entries()[0]["state"], "acknowledged")

    def _make_uncertain(self):
        self.store.stage_publish(self.repo, self.arguments)
        result = self.store.deliver(lambda *args: (_ for _ in ()).throw(
            requests.RequestClientError("owner-transport-failed")
        ))
        self.assertEqual(result[0]["state"], "uncertain")

    def test_committed_but_lost_response_is_read_before_any_repost(self):
        self.store.stage_publish(self.repo, self.arguments)
        calls = []
        def committed_then_lost(suffix, repo, payload):
            calls.append(suffix)
            persisted_states = json.loads((self.directory / "outbox.json").read_text())["entries"]
            self.assertEqual(persisted_states[0]["state"], "uncertain")
            raise requests.RequestClientError("owner-transport-failed")
        self.store.deliver(committed_then_lost)
        self.assertEqual(self.store.list_entries()[0]["state"], "uncertain")
        self.assertEqual(self.store.deliver(lambda *args: self.fail("must not POST while uncertain")), [])

        result = self.store.reconcile(lambda suffix, repo, args: (calls.append(suffix), self.snapshot())[1])
        self.assertEqual(result[0]["state"], "acknowledged")
        self.assertEqual(calls, ["publish", "get"])

    def test_stage_refuses_invalid_or_ambiguous_work_links(self):
        link = self.arguments["dependants"][0]
        bad = [None, {}, "", [], [False], [link] * 129, [link, dict(link, runtime_id="other")],
               [dict(link, work_item_id=True)], [dict(link, runtime_id=None)],
               [dict(link, session_id="s" * 257)], [dict(link, runtime_id="a\0b")],
               [dict(link, session_id="\ud800")], [dict(link, unknown=True)]]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(requests.RequestClientError) as caught:
                self.store.stage_publish(self.repo, dict(self.arguments, dependants=value))
            self.assertEqual(caught.exception.code, "invalid-arguments")
        self.assertFalse(self.directory.exists())

    def test_legacy_invalid_links_cannot_publish_acknowledge_or_block_later_rows(self):
        self.store.stage_publish(self.repo, self.arguments)
        path = self.directory / "outbox.json"
        doc = json.loads(path.read_text())
        good = doc["entries"][0]
        invalid = [{}, "", None, False, 42, [], [{"work_item_id": 42, "session_id": "\ud800"}]]
        for index, value in enumerate(invalid):
            key = f"publish-bad-{index}"
            args = dict(self.arguments, request_id=f"req_bad_{index}", idempotency_key=key,
                        dependants=value)
            doc["entries"].insert(index, dict(good, request_id=args["request_id"],
                                               idempotency_key=key, arguments=args))
        path.write_text(json.dumps(doc))
        publish = Mock(side_effect=requests.RequestClientError("owner-transport-failed"))
        reports = self.store.deliver(publish)
        publish.assert_called_once_with("publish", self.repo, self.arguments)
        self.assertEqual([r.get("error") for r in reports[:-1]], ["outbox-entry-invalid"] * len(invalid))

        # Earlier clients could already have attempted these publications.
        for row in doc["entries"]:
            row.update(state="uncertain", last_error="owner-transport-failed")
        path.write_text(json.dumps(doc))

        def read(suffix, repo, arguments):
            if arguments["request_id"] == self.arguments["request_id"]:
                return self.snapshot()
            return self.snapshot(request_id=arguments["request_id"], dependants=[])

        reports = self.store.reconcile(read)
        self.assertEqual([r["state"] for r in reports], ["uncertain"] * len(invalid) + ["acknowledged"])
        self.assertEqual(self.store.prune_acknowledged(), 1)
        self.assertEqual(len(self.store.list_entries()), len(invalid))

    def test_confirmed_absence_returns_to_retryable_pending(self):
        self._make_uncertain()
        result = self.store.reconcile(lambda *args: (_ for _ in ()).throw(requests.RequestClientError("not-found")))
        self.assertEqual(result[0]["result"], "confirmed-absent")
        self.assertEqual(self.store.list_entries()[0]["state"], "pending")

    def test_changed_packet_and_malformed_snapshot_stay_uncertain(self):
        self._make_uncertain()
        changed = self.snapshot(packet={"summary": "changed"})
        result = self.store.reconcile(lambda *args: changed)
        self.assertEqual(result[0]["state"], "uncertain")
        self.assertEqual(self.store.list_entries()[0]["state"], "uncertain")

        malformed = self.snapshot()
        malformed.pop("dependants")
        result = self.store.reconcile(lambda *args: malformed)
        self.assertEqual(result[0]["state"], "uncertain")
        self.assertEqual(result[0]["error"], "owner-snapshot-mismatch")

        changed_dependants = self.snapshot(dependants=[])
        result = self.store.reconcile(lambda *args: changed_dependants)
        self.assertEqual(result[0]["state"], "uncertain")
        self.assertEqual(result[0]["error"], "owner-snapshot-mismatch")

    def test_revoked_owner_read_stays_uncertain_and_does_not_post(self):
        self._make_uncertain()
        result = self.store.reconcile(lambda *args: (_ for _ in ()).throw(requests.RequestClientError("authority-required")))
        self.assertEqual(result[0]["state"], "uncertain")
        self.assertEqual(result[0]["error"], "authority-required")
        self.assertEqual(self.store.deliver(lambda *args: self.fail("must not POST while uncertain")), [])

    def test_only_acknowledged_rows_can_be_pruned(self):
        self.store.stage_publish(self.repo, self.arguments)
        self.assertEqual(self.store.prune_acknowledged(), 0)
        self.store.deliver(lambda suffix, repo, payload: {
            "request_id": payload["request_id"], "revision": 1, "replayed": False,
        })
        self.assertEqual(self.store.prune_acknowledged(), 1)
        self.assertEqual(self.store.list_entries(), [])

    def test_load_rejects_tampered_rows_and_more_than_200_rows(self):
        self.store.stage_publish(self.repo, self.arguments)
        data = self.directory / "outbox.json"
        valid = json.loads(data.read_text())
        row = valid["entries"][0]
        malformed = (
            {**row, "unexpected": "field"},
            {**row, "state": []},
            {**row, "arguments": {**row["arguments"], "idempotency_key": "different"}},
            {**row, "arguments": {**row["arguments"], "rawTranscript": "private"}},
        )
        for bad_row in malformed:
            with self.subTest(row=bad_row):
                data.write_text(json.dumps({"schema": valid["schema"], "entries": [bad_row]}))
                with self.assertRaises(requests.RequestClientError) as caught:
                    self.store.list_entries()
                self.assertEqual(caught.exception.code, "outbox-storage-invalid")
        data.write_text(json.dumps({"schema": valid["schema"], "entries": [row, row]}))
        with self.assertRaises(requests.RequestClientError) as caught:
            self.store.list_entries()
        self.assertEqual(caught.exception.code, "outbox-storage-invalid")
        data.write_text('{"schema":"operator-request-outbox/v1","entries":[],"entries":[]}')
        with self.assertRaises(requests.RequestClientError) as caught:
            self.store.list_entries()
        self.assertEqual(caught.exception.code, "outbox-storage-invalid")
        duplicated_nested_key = json.dumps(valid).replace(
            '"required_outcome": "The operator runs the checked migration command."',
            '"required_outcome": "first", "required_outcome": "second"',
        )
        data.write_text(duplicated_nested_key)
        with self.assertRaises(requests.RequestClientError) as caught:
            self.store.list_entries()
        self.assertEqual(caught.exception.code, "outbox-storage-invalid")
        data.write_text(" " * (self.store.MAX_BYTES + 1))
        with self.assertRaises(requests.RequestClientError) as caught:
            self.store.list_entries()
        self.assertEqual(caught.exception.code, "outbox-storage-invalid")
        data.write_text(json.dumps({"schema": valid["schema"], "entries": [row] * 201}))
        with self.assertRaises(requests.RequestClientError) as caught:
            self.store.list_entries()
        self.assertEqual(caught.exception.code, "outbox-storage-invalid")
        data.write_text(json.dumps({"schema": valid["schema"], "entries": [], "extra": True}))
        with self.assertRaises(requests.RequestClientError) as caught:
            self.store.list_entries()
        self.assertEqual(caught.exception.code, "outbox-storage-invalid")


class ContinuationReadyTests(unittest.TestCase):
    request_id = "req_01JZZZZZZZZZZZZZZZZZZZZZZZ"

    def packet(self, *, stale=False):
        return {
            "schema": "operator-request-continuation-ready/v1",
            "owner": {"repo_id": "sprintctl", "read_operation": "work.request.continuation-v1"},
            "request_id": self.request_id, "request_revision": 4,
            "resolution": {"event_revision": 4, "basis": "human-attestation",
                           "event_recorded_at": "2026-10-24T00:02:00Z"},
            "dependants": [{"work_item_id": 55, "session_id": "old-session", "work_revision": "work-r7",
                            "current_work_revision": "work-r8" if stale else "work-r7",
                            "state": "needs-refresh" if stale else "continuation-ready"}],
        }

    def owner(self, packet=None, error=None):
        value = self.packet() if packet is None else packet
        class Owner:
            def __init__(self): self.calls = []
            def invoke(self, suffix, repo, args):
                self.calls.append((suffix, repo, args))
                if suffix != "continuation":
                    raise AssertionError("consumer composed separate owner reads")
                if error:
                    raise requests.RequestClientError(error)
                return value
        return Owner()

    def test_one_owner_read_produces_the_metadata_only_successor_packet(self):
        owner = self.owner()
        value = requests.continuation_ready_packet(owner, "sprintctl", self.request_id)
        self.assertEqual(value, self.packet())
        self.assertEqual(owner.calls, [("continuation", "sprintctl", {"request_id": self.request_id})])

    def test_stale_work_link_remains_needs_refresh(self):
        value = requests.continuation_ready_packet(self.owner(self.packet(stale=True)), "sprintctl", self.request_id)
        self.assertEqual(value["dependants"][0]["state"], "needs-refresh")

    def test_owner_refusals_never_fall_back_to_partial_reads(self):
        for code in ("continuation-not-ready", "resolution-evidence-unavailable", "authority-required",
                     "owner-capability-unavailable", "owner-transport-failed"):
            with self.subTest(code=code):
                owner = self.owner(error=code)
                with self.assertRaises(requests.RequestClientError) as caught:
                    requests.continuation_ready_packet(owner, "sprintctl", self.request_id)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual([call[0] for call in owner.calls], ["continuation"])

    def test_malformed_or_foreign_owner_packets_are_refused(self):
        changes = (
            lambda v: v.update(request_id="req_01JYYYYYYYYYYYYYYYYYYYYYYY"),
            lambda v: v.update(request_revision=True),
            lambda v: v.update(extra="unexpected"),
            lambda v: v["owner"].update(repo_id="foreign"),
            lambda v: v["owner"].update(read_operation="work.request.get-v1"),
            lambda v: v["resolution"].update(event_revision=3),
            lambda v: v["resolution"].update(event_recorded_at="yesterday"),
            lambda v: v["resolution"].update(basis="caller-verified"),
            lambda v: v["resolution"].update(protected_effect_authorized=True),
            lambda v: v["dependants"][0].update(work_item_id=requests._MAX_SAFE_INTEGER + 1),
            lambda v: v["dependants"][0].update(session_id=""),
            lambda v: v["dependants"][0].update(runtime_id="unsupported-extra-field"),
            lambda v: v["dependants"][0].update(current_work_revision=None),
            lambda v: v["dependants"][0].update(current_work_revision="different"),
            lambda v: v["dependants"].append(dict(v["dependants"][0])),
        )
        for change in changes:
            with self.subTest(change=change):
                value = self.packet()
                change(value)
                with self.assertRaises(requests.RequestClientError) as caught:
                    requests.continuation_ready_packet(self.owner(value), "sprintctl", self.request_id)
                self.assertEqual(caught.exception.code, "continuation-snapshot-invalid")

    def test_continuation_tool_advertises_only_read_semantics(self):
        tool = requests._tool("continuation")
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertTrue(tool["annotations"]["idempotentHint"])
        self.assertFalse(tool["annotations"]["destructiveHint"])

    def test_native_mcp_continuation_preserves_stale_dependants_and_refuses_mislabeled_packets(self):
        packet = self.packet(stale=True)
        owner = self.owner(packet)
        args = {"request_id": self.request_id}
        server = requests.MCPServer(lambda: owner)
        message = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "operator_request_continuation",
                       "arguments": {"repo_id": "sprintctl", "arguments": args}},
        }
        accepted = server.handle(message)["result"]
        self.assertFalse(accepted["isError"])
        self.assertEqual(accepted["structuredContent"], packet)
        packet["dependants"][0]["state"] = "continuation-ready"
        refusal = server.handle(message)["result"]
        self.assertTrue(refusal["isError"])
        self.assertEqual(refusal["structuredContent"]["code"], "continuation-snapshot-invalid")
        self.assertEqual(owner.calls, [("continuation", "sprintctl", args)] * 2)

    def test_invoke_continuation_refuses_a_packet_from_a_different_repository(self):
        packet = self.packet()
        packet["owner"]["repo_id"] = "foreign"
        owner = self.owner(packet)
        owner.close = Mock()
        arguments = {"request_id": self.request_id}
        with patch.object(requests, "VuoroRequestOwner", return_value=owner), \
                patch.object(requests.sys, "stdin", StringIO(json.dumps(arguments))), \
                patch.object(requests.sys, "stdout", StringIO()) as stdout, \
                patch.object(requests.sys, "stderr", StringIO()) as stderr:
            exit_code = requests.main([
                "invoke", "continuation", "--repo", "sprintctl",
                "--arguments", "-", "--profile", "/unused/profile",
            ])
        self.assertEqual(exit_code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("continuation-snapshot-invalid", stderr.getvalue())
        self.assertEqual(owner.calls, [("continuation", "sprintctl", arguments)])
        owner.close.assert_called_once()

    def test_reconciliation_rejects_unsafe_dependent_identity(self):
        expected = {"work_item_id": 55, "session_id": "old-session"}
        snapshot = {"request_id": self.request_id, "revision": 4, "state": "open", "freshness": "current",
                    "packet": complete_packet(), "created_at": "2026-10-24T00:00:00Z",
                    "updated_at": "2026-10-24T00:02:00Z",
                    "dependants": [{**expected, "runtime_id": "codex-local", "work_revision": "work-r7",
                                    "current_work_revision": "work-r7", "source_changed": False, "state": "active",
                                    "attached_at": "2026-10-24T00:00:00Z", "withdrawn_at": None}]}
        for change in ({"work_item_id": requests._MAX_SAFE_INTEGER + 1}, {"runtime_id": ""}):
            with self.subTest(change=change):
                row = {"request_id": self.request_id,
                       "arguments": {"packet": snapshot["packet"], "dependants": [{**expected, **change}]}}
                candidate = {**snapshot, "dependants": [dict(snapshot["dependants"][0])]}
                candidate["dependants"][0].update(change)
                self.assertFalse(requests.LocalRequestOutbox._snapshot_matches(row, candidate))


if __name__ == "__main__":
    unittest.main()
