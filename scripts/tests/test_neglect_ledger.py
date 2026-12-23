"""Distinguish observed deadlines from predictions and unknown prerequisites."""

from copy import deepcopy
from datetime import timedelta
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "neglect_ledger.py"
SPEC = importlib.util.spec_from_file_location("neglect_ledger", SCRIPT)
ledger = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ledger)
FIXTURE = Path(__file__).parent / "fixtures/neglect/renewal-observations.json"


class LedgerFixtureCase(unittest.TestCase):
    def setUp(self):
        fixture = json.loads(FIXTURE.read_text())
        self.inventory = fixture["inventory"]
        self.at = ledger.timestamp(fixture["observed_at"])
        self.expected = fixture["expected"]
        self.snapshot = {
            "schema_version": 1, "inventory_id": self.inventory["inventory_id"],
            "inventory_digest": ledger.digest(self.inventory), "collected_at": fixture["observed_at"],
            "collector_host": "synthetic-fixture", "collector_digest": "0" * 64,
            "observations": fixture["observations"],
        }

    def evaluate(self):
        self.snapshot["inventory_digest"] = ledger.digest(self.inventory)
        return ledger.evaluate(self.inventory, self.snapshot, self.at)

    def row(self, report, identifier):
        return next(row for row in report["obligations"] if row["id"] == identifier)


class NeglectLedgerTests(LedgerFixtureCase):
    def test_independent_fixture_expectations(self):
        report = self.evaluate()
        self.assertEqual(report["coverage"], self.expected["coverage"])
        self.assertEqual(report["first_failure"]["status"], self.expected["first_failure_status"])
        self.assertEqual(report["earliest_known_conditional_limit"], self.expected["conditional_limit"])
        self.assertEqual(self.row(report, "certificate")["renewal"]["status"], self.expected["certificate_renewal_status"])
        self.assertEqual(self.row(report, "drill")["due_at"], self.expected["drill_due_at"])
        self.assertEqual(self.row(report, "drill")["deadline_type"], self.expected["drill_deadline_type"])

    def test_blocked_renewal_discriminates_from_working_automation(self):
        self.snapshot["observations"][1].update(state="blocked", reason="timer_inactive")
        report = self.evaluate()
        limit = report["earliest_known_conditional_limit"]
        self.assertEqual(limit["subject_id"], "certificate")
        self.assertEqual(limit["at"], "2026-11-14T10:00:00Z")
        self.assertFalse(limit["outage_prediction"])
        self.assertEqual(report["first_failure"]["status"], "unknown")

    def test_active_timer_without_success_is_not_proven_renewal(self):
        del self.snapshot["observations"][1]["last_success_at"]
        report = self.evaluate()
        self.assertEqual(self.row(report, "renewal")["observation"]["reason"], "renewal_success_unknown")
        self.assertEqual(self.row(report, "certificate")["renewal"]["status"], "unknown")

    def test_source_configuration_does_not_become_current_observation(self):
        self.snapshot["observations"][0]["basis"] = "source"
        report = self.evaluate()
        self.assertEqual(self.row(report, "certificate")["observation"]["reason"], "source_only_evidence")
        self.assertIsNone(self.row(report, "certificate")["due_at"])

    def test_stale_and_future_receipts_do_not_count_as_observed(self):
        for value, reason in ((self.at - timedelta(hours=2), "stale_receipt"), (self.at + timedelta(seconds=1), "future_receipt")):
            with self.subTest(reason=reason):
                self.snapshot["observations"][0]["observed_at"] = ledger.iso(value)
                report = self.evaluate()
                self.assertEqual(self.row(report, "certificate")["observation"]["reason"], reason)
                self.assertIsNone(self.row(report, "certificate")["due_at"])

    def test_future_renewal_fact_does_not_prove_success(self):
        self.snapshot["observations"][1]["last_success_at"] = "2026-11-14T09:55:00Z"
        report = self.evaluate()
        self.assertEqual(self.row(report, "renewal")["observation"]["state"], "unknown")

    def test_expiry_crossed_after_observation_is_blocked_at_cutoff(self):
        self.snapshot["observations"][0]["due_at"] = "2026-11-13T10:00:00Z"
        report = self.evaluate()
        self.assertEqual(self.row(report, "certificate")["observation"]["reason"], "expiry_reached_at_cutoff")

    def test_recovery_stops_at_first_unresolved_prerequisite(self):
        self.snapshot["observations"] = self.snapshot["observations"][:2]
        report = self.evaluate()
        recovery = self.row(report, "certificate")["recovery"]
        self.assertEqual(recovery["path"], ["certificate", "network"])
        self.assertEqual(recovery["first_unresolved_prerequisite"], "network")
        self.assertEqual(recovery["status"], "unknown")

    def test_missing_edge_evidence_stops_before_healthy_node(self):
        self.inventory["obligations"][0]["recovery_path"][0].pop("evidence_ref")
        report = self.evaluate()
        self.assertEqual(self.row(report, "certificate")["recovery"]["reason"], "dependency_evidence_missing")

    def test_dependency_cycle_requires_each_edge_to_be_evidenced(self):
        self.inventory["obligations"][2]["prerequisites"] = [{"id": "renewal", "basis": "source", "evidence_ref": "fixture:reverse-dependency"}]
        report = self.evaluate()
        cycle = self.row(report, "certificate")["renewal"]
        self.assertEqual(cycle["status"], "cycle")
        self.assertEqual(cycle["path"], ["certificate", "renewal", "network", "renewal"])
        self.assertTrue(all(edge["evidence_ref"] for edge in cycle["edges"]))
        self.assertFalse(cycle["runtime_deadlock_proven"])
        del self.inventory["obligations"][2]["prerequisites"][0]["evidence_ref"]
        report = self.evaluate()
        self.assertEqual(self.row(report, "certificate")["renewal"]["status"], "unknown")

    def test_retention_is_derived_from_actual_recovery_point(self):
        item = self.inventory["obligations"][0]
        item.update(kind="retention", retention_seconds=7 * 86400)
        del item["renewer_id"]
        receipt = self.snapshot["observations"][0]
        receipt.pop("due_at")
        receipt["latest_recovery_point_at"] = "2026-11-12T08:00:00Z"
        report = self.evaluate()
        row = self.row(report, "certificate")
        self.assertEqual(row["due_at"], "2026-11-19T08:00:00Z")
        self.assertEqual(row["due_basis"], "derived")
        self.assertEqual(row["deadline_type"], "retention_boundary")
        self.assertFalse(report["earliest_known_conditional_limit"]["outage_prediction"])

    def test_configured_expiry_does_not_create_a_failure_limit(self):
        self.inventory["obligations"][0]["due"] = {"at": "2026-11-14T10:00:00Z", "basis": "configured", "evidence_ref": "fixture:configuration"}
        self.snapshot["observations"] = []
        report = self.evaluate()
        self.assertEqual(self.row(report, "certificate")["due_basis"], "configured")
        self.assertIsNone(report["earliest_known_conditional_limit"])

    def test_overdue_drill_is_not_an_outage(self):
        self.inventory["obligations"][3]["due"]["at"] = "2026-11-12T00:00:00Z"
        report = self.evaluate()
        self.assertTrue(self.row(report, "drill")["overdue"])
        self.assertIsNone(report["earliest_known_conditional_limit"])

    def test_complete_snapshot_is_still_not_a_future_failure_forecast(self):
        self.snapshot["observations"].append({"subject_id": "drill", "observed_at": ledger.iso(self.at), "evidence_ref": "fixture:drill-observation", "basis": "runtime", "state": "available"})
        report = self.evaluate()
        self.assertEqual(report["coverage"]["unknown"], 0)
        self.assertEqual(report["first_failure"]["reason"], "future_automation_outcomes_are_not_predictions")

    def test_inventory_revision_mismatch_is_rejected(self):
        self.inventory["obligations"][0]["max_age_seconds"] = 1
        with self.assertRaises(ledger.InvalidInput):
            ledger.evaluate(self.inventory, self.snapshot, self.at)

    def test_missing_dependency_must_be_explicit_in_inventory(self):
        self.inventory["obligations"][0]["renewer_id"] = "unlisted"
        with self.assertRaises(ledger.InvalidInput):
            ledger.validate_inventory(self.inventory)

    def test_arbitrary_probe_command_is_rejected(self):
        self.inventory["obligations"][0]["probe"] = {"kind": "command", "command": "echo invalid"}
        with self.assertRaises(ledger.InvalidInput):
            ledger.validate_inventory(self.inventory)

    def test_duplicate_ids_and_receipts_are_rejected(self):
        self.snapshot["observations"].append(deepcopy(self.snapshot["observations"][0]))
        with self.assertRaises(ledger.InvalidInput):
            self.evaluate()
        self.inventory["obligations"].append(deepcopy(self.inventory["obligations"][0]))
        with self.assertRaises(ledger.InvalidInput):
            ledger.validate_inventory(self.inventory)

    def test_dates_need_an_offset(self):
        with self.assertRaises(ledger.InvalidInput):
            ledger.timestamp("2026-11-13T10:00:00")

    def test_markdown_reports_uncertainty(self):
        rendered = ledger.markdown(self.evaluate())
        self.assertIn("3/4 observed; 1 unknown", rendered)
        self.assertIn("proof_obligation / configured", rendered)
        self.assertIn("First failure: unknown", rendered)


class CollectionTests(LedgerFixtureCase):
    def collect_item(self, probe, responses=(), kind="expiry", host="fixture-host"):
        item = deepcopy(self.inventory["obligations"][0])
        item.update(probe=probe, kind=kind)
        calls = []
        queue = list(responses)
        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return queue.pop(0)
        result = ledger.collect_one(item, Path("/nonexistent-fixture-root"), self.at, host, runner)
        return result, calls

    def test_wrong_host_never_reads_certificate(self):
        result, calls = self.collect_item({"kind": "certificate", "path": "client.crt", "collect_on": "other-host"})
        self.assertEqual(result["reason"], "wrong_collection_host")
        self.assertEqual(calls, [])

    def test_certificate_probe_retains_only_expiry(self):
        result, calls = self.collect_item({"kind": "certificate", "path": "client.crt", "collect_on": "fixture-host"}, [subprocess.CompletedProcess([], 0, "notAfter=Nov 14 10:00:00 2026 GMT\n", "DO NOT COPY STDERR")])
        self.assertEqual(result["due_at"], "2026-11-14T10:00:00Z")
        self.assertEqual(result["state"], "available")
        self.assertNotIn("DO NOT COPY", json.dumps(result))
        self.assertEqual(calls[0][0][0:2], ["openssl", "x509"])
        self.assertFalse(calls[0][1].get("shell", False))

    def test_expired_certificate_is_observed_blocked(self):
        result, _ = self.collect_item({"kind": "certificate", "path": "client.crt", "collect_on": "fixture-host"}, [subprocess.CompletedProcess([], 0, "notAfter=Nov 12 10:00:00 2026 GMT\n", "")])
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["reason"], "certificate_expired")

    def test_timer_probe_failure_is_not_an_absent_timer(self):
        probe = {"kind": "systemd_timer", "unit": "fixture.timer", "scope": "user", "collect_on": "fixture-host"}
        result, _ = self.collect_item(probe, [subprocess.CompletedProcess([], 1, "", "bus inaccessible")], kind="renewal")
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(result["reason"], "timer_probe_failed")
        result, _ = self.collect_item(probe, [subprocess.CompletedProcess([], 0, "LoadState=not-found\nActiveState=inactive\nUnitFileState=\n", "")], kind="renewal")
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["reason"], "timer_not_installed")

    def test_empty_success_is_not_an_observed_timer(self):
        result, _ = self.collect_item({"kind": "systemd_timer", "unit": "fixture.timer", "scope": "user", "collect_on": "fixture-host"}, [subprocess.CompletedProcess([], 0, "", "")], kind="renewal")
        self.assertEqual(result["state"], "unknown")

    def test_timer_collects_last_success_without_executing_service(self):
        result, calls = self.collect_item({"kind": "systemd_timer", "unit": "fixture.timer", "service": "fixture.service", "scope": "user", "collect_on": "fixture-host"}, [
            subprocess.CompletedProcess([], 0, "LoadState=loaded\nActiveState=active\nUnitFileState=enabled\n", ""),
            subprocess.CompletedProcess([], 0, "LoadState=loaded\nResult=success\nExecMainStatus=0\nExecMainExitTimestamp=Fri 2026-11-13 09:55:00 UTC\n", ""),
        ], kind="renewal")
        self.assertEqual(result["last_success_at"], "2026-11-13T09:55:00Z")
        self.assertTrue(all(call[0][0:3] == ["systemctl", "--user", "show"] for call in calls))

    def test_relative_path_cannot_escape_inventory(self):
        with self.assertRaises(ledger.InvalidInput):
            ledger.resolve_input("../secret.json", Path("/tmp/inventory"))

    def test_receipt_extra_fields_are_not_copied(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt = deepcopy(self.snapshot["observations"][0])
            receipt["private_key"] = "SECRET_SENTINEL"
            (root / "receipt.json").write_text(json.dumps(receipt))
            item = deepcopy(self.inventory["obligations"][0])
            item["probe"] = {"kind": "receipt", "path": "receipt.json"}
            result = ledger.collect_one(item, root, self.at, "fixture-host", lambda *a, **k: None)
            self.assertEqual(result["state"], "unknown")
            self.assertNotIn("SECRET_SENTINEL", json.dumps(result))

    def test_cli_writes_private_outputs_and_incomplete_exit_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inventory = root / "inventory.json"
            observations = root / "observations.json"
            output = root / "ledger.json"
            readable = root / "ledger.md"
            inventory.write_text(json.dumps(self.inventory))
            observations.write_text(json.dumps(self.snapshot))
            result = subprocess.run([sys.executable, str(SCRIPT), "evaluate", "--inventory", str(inventory), "--observations", str(observations), "--at", ledger.iso(self.at), "--output", str(output), "--markdown", str(readable), "--require-complete"], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(readable.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(output.read_text())["coverage"]["unknown"], 1)
            result = subprocess.run([sys.executable, str(SCRIPT), "collect", "--inventory", str(inventory), "--output", str(inventory)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(inventory.read_text()), self.inventory)

    def test_cli_refuses_to_replace_certificate_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.inventory["obligations"][0]["probe"] = {"kind": "certificate", "path": "public.crt", "collect_on": "fixture-host"}
            (root / "inventory.json").write_text(json.dumps(self.inventory))
            (root / "public.crt").write_text("PUBLIC_CERTIFICATE_SENTINEL")
            result = subprocess.run([sys.executable, str(SCRIPT), "collect", "--inventory", str(root / "inventory.json"), "--output", str(root / "public.crt")], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual((root / "public.crt").read_text(), "PUBLIC_CERTIFICATE_SENTINEL")


class ReviewRegressionTests(LedgerFixtureCase):
    """One or more cases per independent review finding on the first version."""

    def retention(self, **receipt_facts):
        item = self.inventory["obligations"][0]
        item.update(kind="retention", retention_seconds=86400)
        receipt = self.snapshot["observations"][0]
        receipt.pop("due_at")
        receipt.update(receipt_facts)
        return item

    def test_past_retention_boundary_never_reads_available(self):
        self.retention(latest_recovery_point_at="2026-10-01T00:00:00Z")
        del self.inventory["obligations"][0]["renewer_id"]
        network = self.inventory["obligations"][2]
        network["recovery_path"] = [{"id": "certificate", "basis": "source", "evidence_ref": "fixture:through"}]
        report = self.evaluate()
        row = self.row(report, "certificate")
        self.assertEqual(row["observation"]["state"], "blocked")
        self.assertEqual(row["observation"]["reason"], "due_reached_at_cutoff")
        self.assertEqual(self.row(report, "network")["recovery"]["status"], "blocked")
        self.assertIn("| 2026-10-02T00:00:00Z | yes |", ledger.markdown(report))

    def test_past_due_blocks_renewal_paths_and_observed_or_configured_dates(self):
        self.snapshot["observations"][1]["due_at"] = "2026-11-13T09:00:00Z"
        self.inventory["obligations"][3]["due"]["at"] = "2026-11-12T00:00:00Z"
        self.snapshot["observations"].append({"subject_id": "drill", "observed_at": ledger.iso(self.at), "evidence_ref": "fixture:drill", "basis": "runtime", "state": "available"})
        report = self.evaluate()
        self.assertEqual(self.row(report, "certificate")["renewal"]["status"], "blocked")
        self.assertEqual(self.row(report, "drill")["observation"]["state"], "blocked")
        del self.snapshot["observations"][-1]["state"]
        self.snapshot["observations"][-1].update(state="available", due_at="2026-11-13T10:00:00Z")
        del self.inventory["obligations"][3]["due"]
        self.assertEqual(self.row(self.evaluate(), "drill")["observation"]["state"], "blocked")

    def test_missing_boundary_is_unknown_and_blocked_renewer_keeps_the_limit(self):
        self.snapshot["observations"][1].update(state="blocked", reason="timer_inactive")
        for kind in ("expiry", "retention"):
            with self.subTest(kind=kind):
                self.inventory["obligations"][0]["kind"] = kind
                self.snapshot["observations"][0].pop("due_at", None)
                report = self.evaluate()
                self.assertEqual(self.row(report, "certificate")["observation"]["reason"], f"{kind}_boundary_unknown")
                self.assertIn("certificate", report["coverage"]["unknown_ids"])
                self.assertEqual([(limit["subject_id"], limit["at"]) for limit in report["conditional_limits"]], [("certificate", None)])
                self.assertIsNone(report["earliest_known_conditional_limit"])
                self.assertIn("Renewal blocked for certificate, boundary date unknown", ledger.markdown(report))

    def test_renewer_must_be_a_renewal_obligation(self):
        self.inventory["obligations"][0]["renewer_id"] = "network"
        with self.assertRaisesRegex(ledger.InvalidInput, "renewal obligation"):
            ledger.validate_inventory(self.inventory)

    def test_one_bad_receipt_does_not_abort_collection(self):
        good = self.snapshot["observations"][2]
        for bad in ({"state": []}, {"basis": {}}, {"observed_at": "0001-01-01T00:00:00+14:00"}, {"reason": "\ud800"}, None):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "bad.json").write_text("[" * 100000 if bad is None else json.dumps(self.snapshot["observations"][0] | bad))
                (root / "good.json").write_text(json.dumps(good))
                self.inventory["obligations"][0]["probe"] = {"kind": "receipt", "path": "bad.json"}
                self.inventory["obligations"][2]["probe"] = {"kind": "receipt", "path": "good.json"}
                observations = ledger.collect(self.inventory, root, self.at, "fixture-host")["observations"]
                self.assertEqual((observations[0]["state"], observations[0]["reason"]), ("unknown", "invalid_receipt"))
                self.assertEqual(observations[2]["state"], "available")

    def test_deadline_overflow_makes_only_that_entry_unknown(self):
        self.retention(latest_recovery_point_at="2026-11-13T09:00:00Z")["retention_seconds"] = 10**20
        report = self.evaluate()
        self.assertEqual(self.row(report, "certificate")["observation"]["reason"], "deadline_out_of_range")
        self.assertEqual(self.row(report, "network")["observation"]["state"], "available")

    def test_size_limit_and_regular_file_are_enforced(self):
        with tempfile.TemporaryDirectory() as directory:
            large = Path(directory) / "large.json"
            large.write_text("{}" + " " * ledger.MAX_JSON_BYTES)
            with self.assertRaisesRegex(ledger.InvalidInput, "size limit"):
                ledger.read_json(large)
            fifo = Path(directory) / "fifo"
            os.mkfifo(fifo)
            for path in (fifo, Path("/dev/zero")):
                with self.subTest(path=path), self.assertRaisesRegex(ledger.InvalidInput, "regular file"):
                    ledger.read_json(path)

    def test_null_reason_renders(self):
        self.snapshot["observations"][0]["reason"] = None
        report = self.evaluate()
        self.assertEqual(self.row(report, "certificate")["observation"]["reason"], "observed_available")
        self.assertIn("observed_available", ledger.markdown(report))

    def test_stale_renewal_success_is_not_proven_renewal(self):
        self.snapshot["observations"][1]["last_success_at"] = ledger.iso(self.at - timedelta(seconds=3601))
        report = self.evaluate()
        self.assertEqual(self.row(report, "renewal")["observation"]["reason"], "renewal_success_stale")
        self.assertEqual(self.row(report, "certificate")["renewal"]["status"], "unknown")

    def collect_timer(self, active, result="success", status="0", load="loaded", ended="Fri 2026-11-13 09:55:00 UTC"):
        item = deepcopy(self.inventory["obligations"][1])
        item["probe"] = {"kind": "systemd_timer", "unit": "fixture.timer", "service": "fixture.service", "scope": "user", "collect_on": "fixture-host"}
        queue = [
            subprocess.CompletedProcess([], 0, f"LoadState=loaded\nActiveState={active}\n", ""),
            subprocess.CompletedProcess([], 0, f"LoadState={load}\nResult={result}\nExecMainStatus={status}\nExecMainExitTimestamp={ended}\n", ""),
        ]
        return ledger.collect_one(item, Path("/nonexistent-fixture-root"), self.at, "fixture-host", lambda argv, **kwargs: queue.pop(0))

    def test_inactive_loaded_timer_is_blocked(self):
        observed = self.collect_timer("inactive")
        self.assertEqual((observed["state"], observed["reason"]), ("blocked", "timer_inactive"))

    def test_failed_service_result_supplies_no_success(self):
        self.assertNotIn("last_success_at", self.collect_timer("active", result="exit-code"))
        self.assertNotIn("last_success_at", self.collect_timer("active", status="1"))

    def test_failed_service_blocks_an_active_timer_and_paths_through_it(self):
        observed = self.collect_timer("active", result="exit-code", status="1")
        self.assertEqual((observed["state"], observed["reason"]), ("blocked", "timer_service_failed"))
        self.assertEqual(self.collect_timer("inactive", result="exit-code")["reason"], "timer_inactive")
        for missing in ({"result": ""}, {"load": "not-found", "ended": ""}, {"ended": ""}, {"load": "not-found"}):
            with self.subTest(missing=missing):
                absent = self.collect_timer("active", **missing)
                self.assertEqual((absent["state"], absent["reason"]), ("unknown", "service_probe_failed"))
        self.assertEqual(self.collect_timer("active")["state"], "available")
        self.inventory["obligations"][1]["kind"] = "prerequisite"
        self.snapshot["observations"][1] = observed
        self.inventory["obligations"][2]["recovery_path"] = [{"id": "renewal", "basis": "source", "evidence_ref": "fixture:timer"}]
        del self.inventory["obligations"][0]["renewer_id"]
        self.assertEqual(self.row(self.evaluate(), "network")["recovery"]["status"], "blocked")

    def test_observed_date_governs_over_lapsed_derived_or_configured_dates(self):
        item = self.retention(latest_recovery_point_at="2026-10-01T00:00:00Z", due_at="2026-12-01T00:00:00Z")
        item["due"] = {"at": "2026-10-01T00:00:00Z", "basis": "configured", "evidence_ref": "fixture:old"}
        row = self.row(self.evaluate(), "certificate")
        self.assertEqual((row["observation"]["state"], row["due_basis"], row["overdue"]), ("available", "observed", False))
        del self.snapshot["observations"][0]["due_at"]
        row = self.row(self.evaluate(), "certificate")
        self.assertEqual((row["observation"]["state"], row["due_basis"]), ("blocked", "derived"))

    def test_boundary_instants(self):
        self.snapshot["observations"][0]["observed_at"] = ledger.iso(self.at - timedelta(seconds=self.inventory["obligations"][0]["max_age_seconds"]))
        self.assertEqual(self.row(self.evaluate(), "certificate")["observation"]["state"], "available")
        self.snapshot["observations"][0]["due_at"] = ledger.iso(self.at)
        self.assertTrue(self.row(self.evaluate(), "certificate")["overdue"])

    def test_future_recovery_point_is_not_evidence(self):
        self.retention(latest_recovery_point_at=ledger.iso(self.at + timedelta(seconds=1)))
        self.assertEqual(self.row(self.evaluate(), "certificate")["observation"]["reason"], "future_receipt_fact")

    def test_unhashable_values_are_refused_cleanly(self):
        original = deepcopy(self.inventory)
        for path in (("kind",), ("probe", "kind"), ("probe", "scope")):
            with self.subTest(path=path):
                self.inventory = deepcopy(original)
                item = self.inventory["obligations"][1]
                item["probe"] = {"kind": "systemd_timer", "unit": "fixture.timer", "scope": "user", "collect_on": "fixture-host"}
                target = item if len(path) == 1 else item["probe"]
                target[path[-1]] = []
                with self.assertRaises(ledger.InvalidInput):
                    ledger.validate_inventory(self.inventory)

    def test_unit_names_must_be_literal(self):
        for key, value in (("unit", "-H.timer"), ("unit", "a b.timer"), ("unit", "*.timer"), ("unit", "fixture.service"), ("service", "--all.service")):
            with self.subTest(value=value):
                probe = {"kind": "systemd_timer", "unit": "fixture.timer", "scope": "user", "collect_on": "fixture-host", key: value}
                self.inventory["obligations"][1]["probe"] = probe
                with self.assertRaisesRegex(ledger.InvalidInput, "literal systemd unit"):
                    ledger.validate_inventory(self.inventory)

    def test_command_meets_operator_interface_contract(self):
        checker = SCRIPT.with_name("cli_contract.py")
        result = subprocess.run([sys.executable, str(checker), "--command", "collect", "--", sys.executable, str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout)


if __name__ == "__main__":
    unittest.main()
