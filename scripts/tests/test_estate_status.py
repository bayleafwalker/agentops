"""Tests for scripts/estate_status.py (`agentops estate status`).

Everything replays recorded, redacted probe fixtures
(fixtures/estate_status/live-2026-10-14, captured with `--record` from a read-only
live run) or synthetic fact dictionaries; nothing here touches the network, a
cluster or a remote host.
"""

from __future__ import annotations

import copy
import http.server
import importlib.util
import io
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import os
import threading
import time
from unittest import mock
import unittest
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
FIXTURES = Path(__file__).resolve().parent / "fixtures/estate_status/live-2026-10-14"

SPEC = importlib.util.spec_from_file_location("estate_status", SCRIPTS / "estate_status.py")
assert SPEC and SPEC.loader
estate = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = estate
SPEC.loader.exec_module(estate)

sys.path.insert(0, str(SCRIPTS))
import schema_check  # noqa: E402

SCHEMA = json.loads((ROOT / "environment-record/estate-status-v1.schema.json").read_text())
T = "2026-10-14T00:00:00Z"
OTHER = "sha256:" + "1" * 64


class CloudCredentialHardeningTests(unittest.TestCase):
    def test_flux_source_observation_survives_redaction_of_unrelated_document(self):
        manifest = """\
kind: GitRepository
spec:
  url: https://example.test/org/project
  ref: {tag: v1}
---
kind: Kustomization
metadata: {name: project-operators, namespace: flux-system}
"""
        probe = estate.Probe()
        probe.register_secret("synthetic-operator-proof")
        with mock.patch.object(estate, "_run_child", return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout=manifest, stderr=""
        )):
            unfiltered = estate.git(probe, "unfiltered", Path("."), "show", "main:source.yaml")
            self.assertFalse(estate.is_known(estate.from_probe(
                unfiltered, "artifact", estate._parse_flux_source,
            )))
            result = estate.git(
                probe, "flux-source", Path("."), "show", "main:source.yaml",
                transform=estate._minimize_flux_source,
            )
        self.assertNotIn("operators", result["stdout"])
        self.assertEqual(estate._parse_flux_source(result), {
            "url": "https://example.test/org/project", "ref": {"tag": "v1"},
        })

    def credential(self, raw, mode=0o600, symlink=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token_path = root / "token"
            token_path.write_bytes(raw)
            token_path.chmod(mode)
            if symlink:
                link = root / "link"
                link.symlink_to(token_path)
                token_path = link
            profile = root / "profile.json"
            profile.write_text(json.dumps({"credential_ref": f"file:{token_path}"}))
            return estate._workspace_credential(profile)

    def test_trailing_line_ending_is_accepted_and_bad_whitespace_rejected(self):
        self.assertEqual(self.credential(b"token\n"), ("token", None))
        self.assertEqual(self.credential(b"token\r\n"), ("token", None))
        for value, reason in ((b"tok en", "whitespace"), (b"a\nb", "whitespace"), (b"", "empty")):
            token, actual = self.credential(value)
            self.assertIsNone(token)
            self.assertIn(reason, actual)

    def test_permissions_symlink_and_bad_characters_are_unknown(self):
        self.assertIn("group/world readable", self.credential(b"token", 0o644)[1])
        self.assertIn("symlink", self.credential(b"token", symlink=True)[1])
        for value in ("☃".encode(), b"a\x00b", b"a\x7fb"):
            self.assertIsNone(self.credential(value)[0])

    def test_special_files_and_oversize_credentials_are_rejected_without_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile.json"
            fifo = root / "fifo"
            os.mkfifo(fifo, 0o600)
            profile.write_text(json.dumps({"credential_ref": f"file:{fifo}"}))
            result = []
            thread = threading.Thread(target=lambda: result.append(estate._workspace_credential(profile)))
            thread.start(); thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertIsNone(result[0][0])
            directory = root / "dir"; directory.mkdir()
            self.assertIsNone(estate._read_credential(directory, "test")[0])
            oversized = root / "large"; oversized.write_bytes(b"x" * 4097); oversized.chmod(0o600)
            self.assertIsNone(estate._read_credential(oversized, "test")[0])

    def test_any_token_substring_is_redacted_and_auth_errors_hide_body(self):
        token = "zzFAKEtok3nQ9x7Lm2Pv8Rw4Ks6Hd1Jf5Gb0Nc"
        class Response:
            def __init__(self, status, body): self.status, self.body = status, body; self.headers = {"Content-Type": "text/plain"}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, _limit): return self.body.encode()
        for status, fragment in ((401, token[5:15]), (403, token[-12:]), (200, token[3:20]), (200, token[4:16])):
            opener = mock.MagicMock(); opener.open.return_value = Response(status, "echo=" + fragment)
            with self.subTest(status=status, fragment=fragment), mock.patch.object(
                    estate.urllib.request, "build_opener", return_value=opener):
                result = estate.Probe().http("echo", "http://fixture.invalid/",
                                             secret_headers={"Authorization": "Bearer " + token})
                self.assertNotIn(fragment, json.dumps(result))
                if status in (401, 403): self.assertEqual(result["error"], f"HTTP {status}: ")

    def test_header_value_exception_is_fixed_and_operator_uses_hardened_reader(self):
        token = "zzFAKEtok3nQ9x7Lm2Pv8Rw4Ks6Hd1Jf5Gb0Nc"
        opener = mock.MagicMock(); opener.open.side_effect = ValueError(f"Invalid header value b'Bearer {token}'")
        with mock.patch.object(estate.urllib.request, "build_opener", return_value=opener):
            result = estate.Probe().http("bad", "http://fixture.invalid/",
                                         secret_headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(result["error"], "request header rejected")
        self.assertNotIn(token, json.dumps(result))
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "operator"; directory.mkdir()
            self.assertIsNone(estate._read_credential(directory, "operator credential")[0])
            binary = Path(tmp) / "binary"; binary.write_bytes(b"\xff"); binary.chmod(0o600)
            self.assertIsNone(estate._read_credential(binary, "operator credential")[0])

    def test_secret_redirect_refused_and_response_partial_echo_redacted(self):
        second_host_requests = []
        fake_fp = mock.MagicMock()
        fake_headers = {"Location": "http://127.0.0.1:9999/"}
        redirect_error = estate.urllib.error.HTTPError("http://127.0.0.1:9998/", 302,
                                                        "Found", fake_headers, fake_fp)
        opener = mock.MagicMock()
        opener.open.side_effect = redirect_error
        handlers = []
        def fake_build_opener(*items):
            handlers.extend(items)
            return opener
        with mock.patch.object(estate.urllib.request, "build_opener", side_effect=fake_build_opener):
            result = estate.Probe().http("redirect", "http://127.0.0.1:9998/",
                                         secret_headers={"Authorization": "Bearer " + "x" * 40})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "redirect refused")
        self.assertEqual(second_host_requests, [])
        self.assertEqual(opener.open.call_args.args[0].unredirected_hdrs["Authorization"],
                         "Bearer " + "x" * 40)
        with self.assertRaises(estate.urllib.error.HTTPError) as raised:
            handlers[0].redirect_request(opener.open.call_args.args[0], None, 302, "Found",
                                         {"Location": "http://127.0.0.1:9999/"},
                                         "http://127.0.0.1:9999/")
        self.assertIn("redirect refused", str(raised.exception))

    def test_record_redacts_partial_token_echo(self):
        token = "fake-token-value-that-is-long-enough"
        class Response:
            status = 401
            headers = {"Content-Type": "text/plain"}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, _limit): return token[:23].encode()
        opener = mock.MagicMock()
        opener.open.return_value = Response()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                estate.urllib.request, "build_opener", return_value=opener):
            probe = estate.Probe(record=Path(tmp))
            result = probe.http("echo", "http://fixture.invalid/",
                                secret_headers={"Authorization": f"Bearer {token}"})
            fixture = (Path(tmp) / "echo.json").read_text()
            self.assertNotIn(token[:23], json.dumps(result) + fixture)
            self.assertIn("[REDACTED]", fixture)

    def test_replay_cloud_facts_do_not_read_credential(self):
        original = estate._workspace_credential
        estate._workspace_credential = lambda *_: (_ for _ in ()).throw(AssertionError("credential read"))
        try:
            report = replay(["vuoro-cloud"])
            self.assertIn("handshake", by_id(report)["vuoro-cloud"]["usable"])
        finally:
            estate._workspace_credential = original


def k(value):
    return estate.known(value, "artifact", "test", T)


def u(reason="not observed"):
    return estate.unknown(reason, "cluster", "test", T)


def replay(envs=None, directory=FIXTURES):
    probe = estate.Probe(replay=directory)
    return estate.build_report(probe, envs or list(estate.ENVIRONMENTS), fetch=False)


def by_id(report):
    return {env["id"]: env for env in report["environments"]}


def replay_edited(envs, edits):
    """Replay with some fixtures edited: ``edits`` maps fixture file name -> fn(fixture dict)."""
    with tempfile.TemporaryDirectory() as tmp:
        for path in FIXTURES.iterdir():
            fixture = json.loads(path.read_text())
            if path.name in edits:
                edits[path.name](fixture)
            (Path(tmp) / path.name).write_text(json.dumps(fixture))
        return replay(envs, directory=Path(tmp))


_ENVS = None


def env_copy(env_id):
    global _ENVS
    if _ENVS is None:
        _ENVS = by_id(replay())
    return copy.deepcopy(_ENVS[env_id])


def gate_of(derive, env):
    return derive(env)["next_blocking_gate"]


def recovery_of(env):
    derive = {"vuoro-shared": estate.derive_vuoro_shared_recovery,
              "vuoro-cloud": estate.derive_vuoro_cloud_recovery}[env["id"]]
    return derive(env)


class ReplayedLiveRunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = replay()
        cls.envs = by_id(cls.report)

    def test_report_validates_against_schema(self):
        self.assertEqual(schema_check.validate(self.report, SCHEMA), [])
        self.assertEqual(self.report["mode"], "replay")
        self.assertEqual([e["id"] for e in self.report["environments"]], list(estate.ENVIRONMENTS))

    def test_replay_is_reproducible(self):
        self.assertEqual(json.dumps(replay(), sort_keys=True), json.dumps(self.report, sort_keys=True))

    def test_every_fact_has_value_source_time_and_evidence(self):
        for env in self.report["environments"]:
            for path, fact in estate._walk_facts(env):
                with self.subTest(env=env["id"], fact=path):
                    self.assertIn(fact["source"], estate.SOURCES)
                    self.assertTrue(fact["observed_at"])
                    self.assertTrue(fact["evidence"])
                    if fact["status"] == "unknown":
                        self.assertIsNone(fact["value"])
                        self.assertTrue(fact["reason"])

    def test_vuoro_shared_desired_matches_running_and_is_usable(self):
        env = self.envs["vuoro-shared"]
        d, r, us = env["desired"], env["running"], env["usable"]
        self.assertEqual(d["work_schema_pin"]["value"], 25)
        self.assertEqual(d["migration_job"]["value"], "vuoro-work-migrate-v25")
        self.assertTrue(d["manifest_ref_is_remote_main"]["value"])
        self.assertEqual(r["image_digests"]["value"], [d["image_digest"]["value"]])
        self.assertTrue(r["jobs"]["value"]["vuoro-work-migrate-v25"]["complete"])
        for ks in r["kustomizations"]["value"].values():
            self.assertFalse(ks["suspend"])
            self.assertIn(d["deploying_repo_main_sha"]["value"], ks["last_applied_revision"])
        self.assertEqual(us["handshake"]["value"]["compatibility"], "compatible")
        self.assertEqual(us["catalog"]["value"]["operation_count"], 102)
        self.assertEqual(us["catalog"]["value"]["revision"], us["handshake"]["value"]["catalog_revision"])

    def test_git_content_is_stamped_with_remote_observation_not_command_time(self):
        d = self.envs["vuoro-shared"]["desired"]
        self.assertEqual(d["image"]["observed_at"], d["deploying_repo_main_sha"]["observed_at"])

    def test_vuoro_shared_numeric_schema_stays_unknown(self):
        fact = self.envs["vuoro-shared"]["usable"]["work_schema_version"]
        self.assertEqual(fact["status"], "unknown")
        self.assertIn("database role", fact["reason"])

    def test_vuoro_shared_gate_and_forward_only_recovery(self):
        env = self.envs["vuoro-shared"]
        self.assertEqual(env["gate"]["next_blocking_gate"]["value"]["gate"], "none")
        self.assertTrue(env["document"]["schema_forward_only"]["value"])
        self.assertIn("(forward only)", env["document"]["schema_forward_only"]["evidence"])
        self.assertEqual(env["gate"]["recovery_class"]["value"]["class"], "forward-fix-or-restore")

    def test_vuoro_shared_receipts_summarised(self):
        receipts = self.envs["vuoro-shared"]["receipts"]
        contexts = [row["context_id"] for row in receipts["appservice"]["value"]]
        self.assertIn("appservice.vuoro.work-schema25-cutover", contexts)
        self.assertTrue(receipts["vuoro"]["value"])

    def test_vuoro_cloud_tunnel_down_leaves_gate_and_recovery_unknown(self):
        env = self.envs["vuoro-cloud"]
        for name in ("deployments", "pod_images", "kustomizations"):
            self.assertEqual(env["running"][name]["status"], "unknown")
            self.assertIn("vuoro-cloud-wg is down", env["running"][name]["reason"])
        gate = env["gate"]["next_blocking_gate"]
        self.assertEqual(gate["status"], "unknown")
        self.assertIn("'holds'", gate["reason"])
        recovery = env["gate"]["recovery_class"]
        self.assertEqual(recovery["status"], "unknown")
        self.assertIn("running.kustomizations", recovery["reason"])
        self.assertIn("held.tenants_in_maintenance", recovery["reason"])

    def test_vuoro_cloud_desired_from_watched_remote_and_tag_tree(self):
        d = self.envs["vuoro-cloud"]["desired"]
        self.assertEqual(d["flux_watched_remote"]["value"]["remote"], "github")
        self.assertEqual(d["flux_watched_remote"]["value"]["canonical_remote"], "origin")
        self.assertEqual(d["predicted_release_tag"]["value"], "v0.1.0-poc.76")
        self.assertIn("selected (predicted)", d["predicted_release_tag"]["evidence"])
        self.assertTrue(d["predicted_release_tag_tree_current"]["value"])
        self.assertEqual(d["deployments"]["status"], "unknown")
        self.assertIn("no recorded fixture", d["deployments"]["reason"])
        self.assertEqual(d["previous_release_tag"]["value"], "v0.1.0-poc.75")
        self.assertIs(d["compatibility_discriminates"]["value"], False)
        self.assertIs(d["compatibility_mirror_agrees"]["value"], True)
        self.assertEqual(d["release_report_card"]["value"]["schema_version"], "vuoro-release-report-card/v1")
        self.assertIn("vuoro-cloud@v0.1.0-poc.76:src/vuoro_cloud/release.py", d["release_report_card"]["evidence"])
        pin = self.envs["vuoro-cloud"]["running"]["tenant_runtime_pin"]
        self.assertEqual(pin["status"], "unknown")
        self.assertIn("controller-consumed", pin["reason"])
        self.assertIn("runtime_image", pin["reason"])
        configured = self.envs["vuoro-cloud"]["running"]["tenant_runtime_pin_configured"]
        self.assertEqual(configured["status"], "unknown")
        self.assertIn("SOPS", configured["reason"])

    def test_no_secret_decryption_probe_was_recorded(self):
        names = {p.name for p in FIXTURES.iterdir()}
        self.assertFalse([n for n in names if "pin" in n])
        for path in FIXTURES.iterdir():
            self.assertNotIn("sops -d", path.read_text())

    def test_hosts(self):
        for host in ("workstation", "devbox"):
            env = self.envs[host]
            doctor = env["usable"]["served_doctor"]["value"]
            self.assertEqual((doctor["status"], doctor["compatible"]), ("ok", True))
            self.assertEqual(doctor["endpoint"], "https://vuoro-shared.apps.kotona.app")
            self.assertEqual(env["running"]["installed_profile"]["value"]["revision"],
                             env["desired"]["client_profile"]["value"]["revision"])
            self.assertEqual(env["gate"]["recovery_class"]["value"]["class"], "image-revert")
            # Recorded after `holds: []` reached agentops main: declared, known, empty.
            holds = env["held"]["declared_host_holds"]
            self.assertEqual((holds["status"], holds["value"]), ("known", []))
            self.assertTrue(holds["evidence"].startswith("declared (from the agentops record):"))
            self.assertEqual([f["fact"] for f in env["summary"]["unknown"]],
                             ["held.inbox_launches_disabled"] if host == "devbox" else
                             ["running.maintenance_health", "gate.next_blocking_gate"])
        # Historical fixtures predate persistent maintenance reporting; it is
        # unknown, rather than invented as healthy. Devbox's checkout was old.
        self.assertEqual(self.envs["workstation"]["gate"]["next_blocking_gate"]["status"], "unknown")
        self.assertEqual(self.envs["devbox"]["gate"]["next_blocking_gate"]["value"]["gate"],
                         "agentops-current")

    def test_markdown_lists_every_unknown_with_reason(self):
        text = estate.render_markdown(self.report)
        self.assertIn("| vuoro-shared | none | forward-fix-or-restore |", text)
        for env in self.report["environments"]:
            for item in env["summary"]["unknown"]:
                self.assertIn(f"`{item['fact']}`", text)


class EmptyReplayTests(unittest.TestCase):
    def test_nothing_observable_is_all_unknown_and_still_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = replay(directory=Path(tmp))
        self.assertEqual(schema_check.validate(report, SCHEMA), [])
        for env in report["environments"]:
            with self.subTest(env=env["id"]):
                self.assertEqual(env["gate"]["recovery_class"]["status"], "unknown")
                self.assertEqual(env["gate"]["next_blocking_gate"]["status"], "unknown")
                self.assertIn("no recorded fixture", json.dumps(env["summary"]["unknown"]))


class VuoroSharedDerivationTests(unittest.TestCase):
    def setUp(self):
        self.env = env_copy("vuoro-shared")
        self.job = self.env["running"]["jobs"]["value"]["vuoro-work-migrate-v25"]

    def recovery(self):
        return recovery_of(self.env)

    def gate(self):
        return gate_of(estate.derive_vuoro_shared_gate, self.env)

    def test_not_started_migration_is_cancel(self):
        self.job.update(complete=False, started=False, active=0)
        self.assertEqual(self.recovery()["value"]["class"], "cancel")
        self.assertEqual(self.gate()["value"]["gate"], "schema-migration")

    def test_running_migration_is_unknown(self):
        self.job.update(complete=False, started=True, active=1)
        self.assertEqual(self.recovery()["status"], "unknown")
        self.assertIn("may commit", self.recovery()["reason"])
        self.assertEqual(self.gate()["value"]["gate"], "schema-migration")

    def test_failed_migration_is_unknown_and_blocks(self):
        self.job.update(complete=False, failed=True)
        self.assertEqual(self.recovery()["status"], "unknown")
        self.assertIn("partially applied", self.recovery()["reason"])
        self.assertIn("partially applied", self.gate()["value"]["detail"])

    def test_ttl_deleted_job_uses_handshake_evidence(self):
        del self.env["running"]["jobs"]["value"]["vuoro-work-migrate-v25"]
        self.assertEqual(self.recovery()["value"]["class"], "forward-fix-or-restore")
        self.assertIn("handshake", self.recovery()["value"]["basis"])

    def test_ttl_deleted_job_without_evidence_is_unknown(self):
        del self.env["running"]["jobs"]["value"]["vuoro-work-migrate-v25"]
        self.env["usable"]["handshake"]["value"]["domains"]["work"]["state"] = "incompatible"
        self.assertEqual(self.recovery()["status"], "unknown")
        self.assertIn("TTL", self.recovery()["reason"])
        self.assertEqual(self.gate()["status"], "unknown")

    def test_rollout_in_flight_after_forward_only_migration(self):
        self.env["desired"]["image_digest"] = k(OTHER)
        self.assertEqual(self.recovery()["value"]["class"], "forward-fix-or-restore")
        self.assertEqual(self.gate()["value"]["gate"], "image-rollout")

    def test_rollout_in_flight_with_reversible_schema_is_cancel(self):
        self.env["document"]["schema_forward_only"] = estate.known(False, "document", "t", T)
        self.env["desired"]["image_digest"] = k(OTHER)
        self.assertEqual(self.recovery()["value"]["class"], "cancel")

    def test_reversible_schema_is_image_revert(self):
        self.env["document"]["schema_forward_only"] = estate.known(False, "document", "t", T)
        self.assertEqual(self.recovery()["value"]["class"], "image-revert")

    def test_later_image_than_migration_is_image_revert(self):
        self.env["desired"]["image_digest"] = k(OTHER)
        self.env["running"]["image_digests"] = k([OTHER])
        self.assertEqual(self.recovery()["value"]["class"], "image-revert")

    def test_newer_runtime_migration_invalidates_declared_recovery_basis(self):
        self.env["desired"]["image_digest"] = k(OTHER)
        self.env["running"]["image_digests"] = k([OTHER])
        jobs = self.env["running"]["jobs"]["value"]
        for state in (
            {"complete": True, "started": True},
            {"active": 1, "started": True},
            {"failed": True, "started": True},
            {"complete": False, "started": False},
        ):
            with self.subTest(state=state):
                jobs["vuoro-work-migrate-v27"] = state
                result = self.recovery()
                self.assertEqual(result["status"], "unknown")
                self.assertIn("vuoro-work-migrate-v27", result["reason"])
                self.assertIn("vuoro-work-migrate-v25", result["reason"])
                # Deployment conformance and rollback assurance are independent.
                self.assertEqual(self.gate()["value"]["gate"], "none")

    def test_older_runtime_migration_does_not_invalidate_declared_basis(self):
        jobs = self.env["running"]["jobs"]["value"]
        jobs["vuoro-work-migrate-v18"] = {"complete": True}
        self.assertEqual(self.recovery()["value"]["class"], "forward-fix-or-restore")

    def test_unknown_forward_only_is_unknown_not_assumed(self):
        self.env["document"]["schema_forward_only"] = estate.unknown("no marker", "document", "t", T)
        result = self.recovery()
        self.assertEqual((result["status"], result["reason"]), ("unknown", "no marker"))

    def test_explicit_schema_pin_joins_exact_observed_operational_job(self):
        d, r = self.env["desired"], self.env["running"]
        d["work_schema_pin_source"] = k("deployment-annotation")
        d["work_schema_pin"] = k(35)
        # The historical declarative migration remains intact; it is not
        # treated as the current operational migration or rollback basis.
        self.assertEqual(d["migration_job"]["value"], "vuoro-work-migrate-v25")
        jobs = r["jobs"]["value"]
        name = "vuoro-work-migrate-v35-fixture-attempt"
        jobs[name] = {"complete": True, "started": True,
                      "images": {"owner": "example.invalid/service@" + d["image_digest"]["value"]}}
        self.assertEqual(self.gate()["value"]["gate"], "none")
        result = self.recovery()
        self.assertEqual(result["value"]["class"], "forward-fix-or-restore")
        self.assertIn(name, result["value"]["basis"])
        self.assertEqual(self.env["usable"]["work_schema_version"]["status"], "unknown")

    def test_same_schema_runtime_binds_retained_migration_image_separately(self):
        d, r = self.env["desired"], self.env["running"]
        d["work_schema_pin_source"] = k("deployment-annotation")
        d["work_schema_pin"] = k(35)
        d["work_migration_image_pin"] = k(OTHER)
        name = "vuoro-work-migrate-v35-fixture-attempt"
        r["jobs"]["value"][name] = {"complete": True, "started": True,
                                      "images": {"owner": "example.invalid/service@" + OTHER}}
        self.assertEqual(self.gate()["value"]["gate"], "none")
        self.assertEqual(self.recovery()["value"]["class"], "image-revert")
        d["work_migration_image_pin"] = estate.unknown("malformed migration image pin", "artifact", "t", T)
        self.assertEqual(self.gate()["status"], "unknown")
        d["work_migration_image_pin"] = k(d["image_digest"]["value"])
        self.assertEqual(self.gate()["status"], "unknown")

    def test_explicit_schema_pin_is_not_migration_evidence_by_itself(self):
        d, r = self.env["desired"], self.env["running"]
        d["work_schema_pin_source"] = k("deployment-annotation")
        d["work_schema_pin"] = k(35)
        self.assertEqual(self.gate()["status"], "unknown")
        self.assertEqual(self.recovery()["status"], "unknown")
        self.assertIn("exactly one", self.gate()["reason"])
        jobs = r["jobs"]["value"]
        name = "vuoro-work-migrate-v35-fixture-attempt"
        jobs[name] = {"complete": True, "started": True, "images": {"owner": "example.invalid/service@" + OTHER}}
        self.assertIn("image does not bind", self.gate()["reason"])
        jobs[name]["images"] = {"owner": "example.invalid/service@" + d["image_digest"]["value"]}
        jobs["vuoro-work-migrate-v35-another"] = dict(jobs[name])
        self.assertEqual(self.gate()["status"], "unknown")
        del jobs["vuoro-work-migrate-v35-another"]
        jobs["vuoro-work-migrate-v36-newer"] = {"complete": True}
        self.assertIn("newer migration", self.gate()["reason"])
        self.assertIn("explicit Work schema 35", self.recovery()["reason"])

    def test_legacy_recovery_recognizes_operational_attempt_suffix(self):
        self.env["running"]["jobs"]["value"]["vuoro-work-migrate-v35-fixture"] = {"complete": True}
        recovery = self.recovery()
        self.assertEqual(recovery["status"], "unknown")
        self.assertIn("vuoro-work-migrate-v35-fixture", recovery["reason"])

    def test_declared_workloads_retains_only_explicit_work_schema_annotation(self):
        y = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: fixture
  annotations:
    appservice.kotona.app/work-schema: "35"
    appservice.kotona.app/work-migration-image-digest: "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    irrelevant: fixture
spec:
  template:
    spec:
      containers:
      - name: service
        image: example.invalid/service
"""
        deploy = estate.declared_workloads({"deployment.yaml": y})["deployments"]["fixture"]
        self.assertEqual(deploy["work_schema_annotation"], "35")
        self.assertEqual(deploy["work_migration_image_annotation"], "sha256:" + "a" * 64)
        self.assertNotIn("annotations", deploy)

    def test_holds(self):
        cases = [
            ("suspended_kustomizations", k(["vuoro-shared"]), "holds"),
            ("suspended_cronjobs", k([{"name": "cnpg-pgdump-age", "declared_suspend": False}]), "holds"),
            ("scaled_below_declared", k([{"name": "vuoro-shared", "replicas": 0, "declared": 1}]), "holds"),
            ("suspended_cronjobs", k([{"name": "break-glass", "declared_suspend": True}]), "none"),
        ]
        for name, value, expected in cases:
            with self.subTest(name=name, expected=expected):
                env = env_copy("vuoro-shared")
                env["held"][name] = value
                self.assertEqual(gate_of(estate.derive_vuoro_shared_gate, env)["value"]["gate"], expected)

    def test_unknown_hold_stops_the_gate(self):
        self.env["held"]["suspended_cronjobs"] = u("kubectl timed out")
        gate = self.gate()
        self.assertEqual(gate["status"], "unknown")
        self.assertIn("kubectl timed out", gate["reason"])

    def test_stale_or_unknown_manifest_ref_is_unknown(self):
        for fact in (k(False), u("ls-remote failed")):
            with self.subTest(fact=fact["status"]):
                self.env["desired"]["manifest_ref_is_remote_main"] = fact
                gate = self.gate()
                self.assertEqual(gate["status"], "unknown")
                self.assertIn("desired-current", gate["reason"])
                recovery = self.recovery()
                self.assertEqual(recovery["status"], "unknown")
                self.assertIn("origin/main", recovery["reason"])

    def test_unapplied_main_blocks(self):
        self.env["desired"]["deploying_repo_main_sha"] = k("f" * 40)
        self.assertEqual(self.gate()["value"]["gate"], "flux-applied")


class RollbackMarkerTests(unittest.TestCase):
    def test_markers(self):
        cases = {
            "# T\n\n## Failure and rollback (forward only)\n": True,
            "## Rollback (forward-only)\n": True,
            "## Rollback (reversible)\n": False,
            "---\nrollback: forward-only\n---\n# T\n": True,
            "---\nrollback: reversible\n---\n": False,
            "## Rollback (not forward only)\n": None,
            "This cutover is not forward only.\n": None,
            "Forward-only migrations are dangerous.\n": None,
            "```\n## Rollback (forward only)\n```\n": None,
            "## Rollback\n\nRestore the dump.\n": None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertIs(estate.parse_rollback_marker(text)[0], expected)


def cloud_full_env(**overrides):
    """vuoro-cloud with the cluster, holds and fleet observed and Flux on the predicted tag."""
    env = env_copy("vuoro-cloud")
    d, r, h, us = env["desired"], env["running"], env["held"], env["usable"]
    tag, sha = d["predicted_release_tag"]["value"], d["predicted_release_tag_sha"]["value"]
    # The historical capture does not contain a composition probe. Explicitly
    # supply the observed workload needed by these synthetic gate scenarios.
    d["deployments"] = k({"vuoro-gateway": {"replicas": 1, "images": {"gateway": f"gateway@{OTHER}"}}})
    r["kustomizations"] = k({n: {"suspend": False, "ready": "True", "reason": "ReconciliationSucceeded",
                                 "last_applied_revision": f"{tag}@sha1:{sha}"}
                             for n in estate.VUORO_CLOUD["kustomizations"]})
    r["deployments"] = k({n: {"replicas": v["replicas"], "ready": v["replicas"]}
                          for n, v in d["deployments"]["value"].items()})
    r["pod_images"] = k([{"pod": f"{n}-abc", "container": "c", "ready": True, "phase": "Running",
                          "image_id": estate.digest_of(next(iter(v["images"].values())))}
                         for n, v in d["deployments"]["value"].items()])
    h["suspended_kustomizations"] = k([])
    h["suspended_cronjobs"] = k([{"name": "vuoro-admin-enrol", "declared_suspend": True}])
    h["scaled_below_declared"] = k([])
    h["tenants_in_maintenance"] = k([])
    r["tenant_runtime_pin"] = k(estate.digest_of(d["compatibility"]["value"]["packages"]["vuoro-service"]))
    us["fleet_rollout"]["value"]["converged"] = True
    return env


class CloudCompositionTests(unittest.TestCase):
    def make_release(self, repo: Path, *, resource="../../apps/active") -> str:
        def write(relative, text):
            path = repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        write(estate.VUORO_CLOUD["flux_source_file"], """apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata: {name: vuoro-cloud-apps, namespace: flux-system}
spec:
  path: ./clusters/app-release
  sourceRef: {kind: GitRepository, name: vuoro-cloud}
""")
        write("clusters/app-release/kustomization.yaml", f"""apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources: [{resource}]
replicas: [{{name: active, count: 3}}]
""")
        for name in ("active", "staged"):
            write(f"apps/{name}/kustomization.yaml", """apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources: [deployment.yaml, secret.yaml]
""")
            write(f"apps/{name}/deployment.yaml", f"""apiVersion: apps/v1
kind: Deployment
metadata: {{name: {name}}}
spec:
  selector: {{matchLabels: {{app: {name}}}}}
  template:
    metadata: {{labels: {{app: {name}}}}}
    spec:
      containers:
        - name: service
          image: service@{OTHER}
          env: [{{name: PASSWORD, value: fixture-not-for-recording}}]
""")
            write(f"apps/{name}/secret.yaml", """apiVersion: v1
kind: Secret
metadata: {name: test-secret}
stringData: {opaque: fixture-not-for-recording}
""")
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "--", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgSign=false",
                        "commit", "-qm", "fixture"], check=True)
        return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                       text=True).strip()

    @unittest.skipUnless(shutil.which("kubectl"), "local Kustomize renderer unavailable")
    def test_composition_uses_pinned_root_and_keeps_only_effective_workloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "source"
            sha = self.make_release(repo)
            # Uncommitted changes are not source evidence.
            (repo / "clusters/app-release/kustomization.yaml").write_text("invalid: worktree")
            record = root / "fixtures"
            fact = estate.Probe(record=record).cloud_app_workloads("composition", repo, sha)
            self.assertTrue(fact["ok"], fact.get("error"))
            value = estate._read_composed_workloads(fact)
            self.assertEqual(value, {"deployments": {
                "active": {"replicas": 3, "images": {"service": f"service@{OTHER}"}},
            }, "cronjobs": {}})
            self.assertNotIn("fixture-not-for-recording", (record / "composition.json").read_text())

    def test_missing_safe_archive_support_is_unknown_without_running_commands(self):
        with mock.patch.object(estate.tarfile, "data_filter", None), \
             mock.patch.object(estate.subprocess, "run") as run:
            fact = estate.Probe().cloud_app_workloads("composition", Path("."), "a" * 40)
        self.assertFalse(fact["ok"])
        self.assertIn("safe tar extraction", fact["error"])
        run.assert_not_called()

    def test_external_base_fails_before_renderer_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "source"
            sha = self.make_release(repo, resource="https://example.invalid/repo/manifests")
            run = estate.subprocess.run
            with mock.patch.object(estate.subprocess, "run", wraps=run) as traced:
                fact = estate.Probe().cloud_app_workloads("composition", repo, sha)
            self.assertFalse(fact["ok"])
            self.assertIn("complete local tree", fact["error"])
            self.assertEqual([call.args[0][0] for call in traced.call_args_list], ["git", "git"])

    def test_renderer_failure_cannot_record_manifest_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "source"
            sha = self.make_release(repo)
            run = estate.subprocess.run

            def run_with_failed_renderer(argv, **kwargs):
                if argv[0] == "kubectl":
                    return subprocess.CompletedProcess(argv, 1, stdout=b"fixture-not-for-recording",
                                                       stderr=b"fixture-not-for-recording")
                return run(argv, **kwargs)

            record = root / "fixtures"
            with mock.patch.object(estate.subprocess, "run", side_effect=run_with_failed_renderer):
                fact = estate.Probe(record=record).cloud_app_workloads("composition", repo, sha)
            self.assertFalse(fact["ok"])
            self.assertEqual(fact["error"], "local Kustomize application build failed")
            self.assertNotIn("fixture-not-for-recording", (record / "composition.json").read_text())

    def test_replayed_composition_feeds_desired_and_empty_evidence_is_unknown(self):
        for deployments, expected in (({"active": {"replicas": 3, "images": {"service": "service"}}},
                                       "known"), ({}, "unknown")):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                record = Path(tmp)
                for path in FIXTURES.iterdir():
                    (record / path.name).write_text(path.read_text())
                (record / "vuoro-cloud.composed-app-workloads.json").write_text(json.dumps({
                    "ok": True, "stdout": json.dumps({"deployments": deployments, "cronjobs": {}}),
                    "evidence": "composed fixture", "observed_at": T,
                }))
                env = by_id(replay(["vuoro-cloud"], directory=record))["vuoro-cloud"]
                fact = env["desired"]["deployments"]
                self.assertEqual(fact["status"], expected)
                if expected == "known":
                    self.assertEqual(fact["value"], deployments)
                else:
                    self.assertEqual(env["gate"]["next_blocking_gate"]["status"], "unknown")


class VuoroCloudDerivationTests(unittest.TestCase):
    def test_fully_observed_applied_release_is_image_revert_and_none(self):
        env = cloud_full_env()
        self.assertEqual(gate_of(estate.derive_vuoro_cloud_gate, env)["value"]["gate"], "none")
        self.assertEqual(recovery_of(env)["value"]["class"], "image-revert")

    def test_unapplied_predicted_tag_is_cancel(self):
        env = cloud_full_env()
        for v in env["running"]["kustomizations"]["value"].values():
            v["last_applied_revision"] = "v0.1.0-poc.75@sha1:" + "e" * 40
        self.assertEqual(recovery_of(env)["value"]["class"], "cancel")
        self.assertEqual(gate_of(estate.derive_vuoro_cloud_gate, env)["value"]["gate"], "flux-applied")

    def test_raised_tenant_schema_floor_is_forward_fix(self):
        env = cloud_full_env()
        env["desired"]["release_report_card"]["value"]["maintenance_required"] = True
        self.assertEqual(recovery_of(env)["value"]["class"], "forward-fix-or-restore")

    def test_every_recovery_input_must_be_known(self):
        for section, name in (("desired", "previous_compatibility"), ("held", "tenants_in_maintenance"),
                              ("usable", "fleet_rollout"), ("running", "pod_images"),
                              ("held", "suspended_cronjobs"), ("desired", "release_ready")):
            with self.subTest(fact=f"{section}.{name}"):
                env = cloud_full_env()
                env[section][name] = u("unobserved")
                result = recovery_of(env)
                self.assertEqual(result["status"], "unknown")
                self.assertIn(f"{section}.{name}", result["reason"])

    def test_report_card_is_never_built_without_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            for path in FIXTURES.iterdir():
                if "previous-tag" not in path.name and "compat-previous" not in path.name:
                    (Path(tmp) / path.name).write_text(path.read_text())
            env = by_id(replay(["vuoro-cloud"], directory=Path(tmp)))["vuoro-cloud"]
        self.assertEqual(env["desired"]["previous_compatibility"]["status"], "unknown")
        self.assertEqual(env["desired"]["release_report_card"]["status"], "unknown")

    def test_moved_tag_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            for path in FIXTURES.iterdir():
                (Path(tmp) / path.name).write_text(path.read_text())
            local = Path(tmp) / "vuoro-cloud.tag.local.json"
            doc = json.loads(local.read_text())
            doc["stdout"] = "f" * 40 + "\n"
            local.write_text(json.dumps(doc))
            env = by_id(replay(["vuoro-cloud"], directory=Path(tmp)))["vuoro-cloud"]
        tree = env["desired"]["predicted_release_tag_tree_current"]
        self.assertEqual(tree["status"], "unknown")
        self.assertIn("moved or re-signed", tree["reason"])
        self.assertEqual(env["desired"]["compatibility"]["status"], "unknown")
        self.assertIn("desired-current", env["gate"]["next_blocking_gate"]["reason"])

    def test_served_compatibility_difference_blocks(self):
        env = cloud_full_env()
        env["running"]["served_compatibility"]["value"]["runtime"] = {"generation": 2, "coexist_with_generations": []}
        self.assertEqual(gate_of(estate.derive_vuoro_cloud_gate, env)["value"]["gate"], "served-compatibility")

    def test_undeclared_suspended_cronjob_blocks(self):
        env = cloud_full_env()
        env["held"]["suspended_cronjobs"] = k([{"name": "backup", "declared_suspend": False}])
        self.assertEqual(gate_of(estate.derive_vuoro_cloud_gate, env)["value"]["gate"], "holds")

    def test_mirror_disagreement_blocks(self):
        env = cloud_full_env()
        env["desired"]["compatibility_mirror_agrees"] = k(False)
        self.assertEqual(gate_of(estate.derive_vuoro_cloud_gate, env)["value"]["gate"], "compatibility-mirror")

    def test_unverifiable_tenant_pin_keeps_gate_unknown(self):
        env = cloud_full_env()
        env["running"]["tenant_runtime_pin"] = u("SOPS")
        gate = gate_of(estate.derive_vuoro_cloud_gate, env)
        self.assertEqual(gate["status"], "unknown")
        self.assertIn("tenant-runtime-pin", gate["reason"])

    def test_pin_mismatch_blocks(self):
        env = cloud_full_env()
        env["running"]["tenant_runtime_pin"] = k("sha256:" + "3" * 64)
        self.assertEqual(gate_of(estate.derive_vuoro_cloud_gate, env)["value"]["gate"], "tenant-runtime-pin")

    def test_runtime_image_reports_only_reader_configuration_on_each_known_source(self):
        base = env_copy("vuoro-cloud")
        want = estate.digest_of(base["desired"]["compatibility"]["value"]["packages"]["vuoro-service"])
        for label, scope in (
            (estate.LEGACY_RUNTIME_PIN_SOURCE, "legacy serving process"),
            (estate.CONFIGURED_RUNTIME_PIN_SOURCE, "mounted default compatibility manifest"),
        ):
            with self.subTest(source=label):
                def edit(fixture):
                    body = json.loads(fixture["body"])
                    body["maintenance_workspaces"] = [{"id": "ws1", "state": "MAINTENANCE", "maintenance_mode": True,
                                                        "since": "2026-10-13T00:00:00Z"}]
                    body["runtime_image"] = {"digest": want, "source": label}
                    fixture["body"] = json.dumps(body)

                report = replay_edited(["vuoro-cloud"], {"vuoro-cloud.rollout-status.json": edit})
                self.assertEqual(schema_check.validate(report, SCHEMA), [])
                env = by_id(report)["vuoro-cloud"]
                self.assertEqual(env["held"]["tenants_in_maintenance"]["value"],
                                 ["ws1 (state=MAINTENANCE, maintenance_mode=True, since=2026-10-13T00:00:00Z)"])
                configured = env["running"]["tenant_runtime_pin_configured"]
                actual = env["running"]["tenant_runtime_pin"]
                self.assertEqual(configured["value"], {"digest": want, "source": label})
                self.assertEqual(configured["source"], "live-api")
                self.assertFalse(estate.is_known(actual))
                self.assertIn(scope, actual["reason"])
                self.assertIn("no controller-load observation", actual["reason"])
                self.assertIsNone(actual["value"])
                self.assertIn("tenant_runtime_pin_configured", estate.render_markdown(report))

    def test_malformed_and_unreviewed_runtime_image_is_unknown(self):
        good = {"digest": "sha256:" + "a" * 64, "source": estate.CONFIGURED_RUNTIME_PIN_SOURCE}
        for value in ({"digest": "latest"}, {"digest": good["digest"]},
                      good | {"digest": "latest"}, good | {"source": "controller-loaded"},
                      good | {"instance_id": "fabricated-controller"}, [], None):
            with self.subTest(value=value):
                def edit(fixture):
                    body = json.loads(fixture["body"])
                    body["runtime_image"] = value
                    fixture["body"] = json.dumps(body)

                report = replay_edited(["vuoro-cloud"], {"vuoro-cloud.rollout-status.json": edit})
                self.assertEqual(schema_check.validate(report, SCHEMA), [])
                running = by_id(report)["vuoro-cloud"]["running"]
                for fact in ("tenant_runtime_pin_configured", "tenant_runtime_pin"):
                    self.assertFalse(estate.is_known(running[fact]))
                    self.assertIn("malformed" if value is not None else "no runtime_image observation",
                                  running[fact]["reason"])

    def test_unreviewed_rollout_schema_cannot_establish_configured_pin(self):
        def edit(fixture):
            body = json.loads(fixture["body"])
            body["schema_version"] = "vuoro-rollout-status/v99"
            body["runtime_image"] = {"digest": "sha256:" + "a" * 64,
                                     "source": estate.CONFIGURED_RUNTIME_PIN_SOURCE}
            fixture["body"] = json.dumps(body)
        report = replay_edited(["vuoro-cloud"], {"vuoro-cloud.rollout-status.json": edit})
        self.assertEqual(schema_check.validate(report, SCHEMA), [])
        running = by_id(report)["vuoro-cloud"]["running"]
        self.assertFalse(estate.is_known(running["tenant_runtime_pin_configured"]))
        self.assertIn("schema is malformed or unreviewed", running["tenant_runtime_pin"]["reason"])

    def test_legacy_reader_mismatch_is_not_an_actual_running_pin_mismatch(self):
        env = cloud_full_env()
        env["running"]["tenant_runtime_pin"] = u("no controller-load observation")
        env["running"]["tenant_runtime_pin_configured"] = k({
            "digest": "sha256:" + "3" * 64, "source": estate.LEGACY_RUNTIME_PIN_SOURCE,
        })
        gate = gate_of(estate.derive_vuoro_cloud_gate, env)
        self.assertEqual(gate["status"], "unknown")
        self.assertIn("no controller-load observation", gate["reason"])

    def test_malformed_known_configured_fact_refuses_gate_without_crash(self):
        env = cloud_full_env()
        env["running"]["tenant_runtime_pin_configured"] = k({"digest": "latest"})
        gate = gate_of(estate.derive_vuoro_cloud_gate, env)
        self.assertEqual(gate["status"], "unknown")
        self.assertIn("configured default runtime pin fact is malformed", gate["reason"])

    def test_matching_configured_pin_cannot_pass_actual_pin_gate(self):
        env = cloud_full_env()
        want = env["running"]["tenant_runtime_pin"]["value"]
        env["running"]["tenant_runtime_pin"] = u("no controller-load observation")
        env["running"]["tenant_runtime_pin_configured"] = k({
            "digest": want, "source": estate.CONFIGURED_RUNTIME_PIN_SOURCE,
        })
        gate = gate_of(estate.derive_vuoro_cloud_gate, env)
        self.assertEqual(gate["status"], "unknown")
        self.assertIn("tenant-runtime-pin", gate["reason"])
        self.assertIn("no controller-load observation", gate["reason"])

    def test_configured_default_mismatch_is_known_drift_not_applied_image(self):
        env = cloud_full_env()
        env["running"]["tenant_runtime_pin"] = u("no controller-load observation")
        env["running"]["tenant_runtime_pin_configured"] = k({
            "digest": "sha256:" + "3" * 64, "source": estate.CONFIGURED_RUNTIME_PIN_SOURCE,
        })
        gate = gate_of(estate.derive_vuoro_cloud_gate, env)
        self.assertEqual(gate["value"]["gate"], "tenant-runtime-pin")
        self.assertIn("configured default", gate["value"]["detail"])
        self.assertIn("not an applied-image observation", gate["value"]["detail"])

    def test_configured_match_does_not_override_independent_actual_mismatch(self):
        env = cloud_full_env()
        want = env["running"]["tenant_runtime_pin"]["value"]
        env["running"]["tenant_runtime_pin_configured"] = k({
            "digest": want, "source": estate.CONFIGURED_RUNTIME_PIN_SOURCE,
        })
        env["running"]["tenant_runtime_pin"] = k("sha256:" + "3" * 64)
        gate = gate_of(estate.derive_vuoro_cloud_gate, env)
        self.assertEqual(gate["value"]["gate"], "tenant-runtime-pin")
        self.assertIn("tenant runtime pin", gate["value"]["detail"])

    def test_tag_match_is_anchored(self):
        sha = "a" * 40
        self.assertTrue(estate.revision_is(f"v0.1.0-poc.7@sha1:{sha}", "v0.1.0-poc.7", sha))
        self.assertFalse(estate.revision_is(f"v0.1.0-poc.76@sha1:{'b' * 40}", "v0.1.0-poc.7", sha))
        self.assertFalse(estate.revision_is(f"v0.1.0-poc.7-rc@sha1:{'b' * 40}", "v0.1.0-poc.7", sha))
        self.assertTrue(estate.revision_is(f"refs/tags/v0.1.0-poc.7@sha1:{sha}", "v0.1.0-poc.7", sha))
        self.assertTrue(estate.revision_is(sha, "v0.1.0-poc.7", sha))
        self.assertFalse(estate.revision_is(f"main@sha1:{sha}xx", "main", sha))
        self.assertFalse(estate.revision_is(None, "main", sha))
        env = cloud_full_env()
        tag = env["desired"]["predicted_release_tag"]["value"]
        for v in env["running"]["kustomizations"]["value"].values():
            v["last_applied_revision"] = f"{tag}6@sha1:{'c' * 40}"  # e.g. poc.766, not poc.76
        self.assertEqual(recovery_of(env)["value"]["class"], "cancel")


ALLOWLIST_TEXT = (ROOT / estate.HELD_ALLOWLIST_REL).read_text()
ALLOWLIST_SCHEMA = json.loads((ROOT / "environment-record/vuoro-cloud-held-workspaces.schema.json").read_text())
HELD = {"01M14W25EYKCEX0BTYK1WHJAAK": "blocker12-canary", "01M3CA7V972W3HQSYWBG7V6JBB": "isolation-proof",
        "01M43WESAQZQB85189TCYRZCVG": "g2-gen71-canary", "01M4H11J5G9RA2DC0XHXRV7VC0": "g3-gen72-canary"}
UNLISTED = "01M5ZZZZZZZZZZZZZZZZZZZZZZ"


def served(wid, **fields):
    return {"id": wid, "state": "READY", "maintenance_mode": True, "active_migration_id": None,
            "since": "2026-10-03T18:28:11Z", **fields}


def with_tenants(workspaces, allowlist_text=ALLOWLIST_TEXT):
    """cloud_full_env with the tenant facts built exactly as collect_vuoro_cloud builds them."""
    env = cloud_full_env()
    h = env["held"]
    h["tenants_in_maintenance"] = k([estate._maintenance_label(w) for w in workspaces])
    try:
        allowlist = k(estate.parse_held_allowlist(allowlist_text))
    except ValueError as error:
        allowlist = u(f"malformed: {error}")
    h["tenant_hold_review"] = estate._tenant_hold_review(k(workspaces), allowlist)
    return env


AGENTOPS_MAIN = json.loads((FIXTURES / "agentops.ls-remote.json").read_text())["stdout"].split()[0]


def replay_cloud(workspaces, allowlist_text=ALLOWLIST_TEXT, local_main=AGENTOPS_MAIN):
    """Full replay with rollout/status serving ``workspaces``, the local agentops origin/main at
    ``local_main`` and the allowlist fixture present."""
    with tempfile.TemporaryDirectory() as tmp:
        for path in FIXTURES.iterdir():
            fixture = json.loads(path.read_text())
            if path.name == "vuoro-cloud.rollout-status.json":
                body = json.loads(fixture["body"])
                body["maintenance_workspaces"] = workspaces
                fixture["body"] = json.dumps(body)
            (Path(tmp) / path.name).write_text(json.dumps(fixture))
        (Path(tmp) / "vuoro-cloud.agentops-main.local.json").write_text(json.dumps(
            {"ok": True, "rc": 0, "stdout": local_main + "\n", "stderr": "", "observed_at": T,
             "evidence": "git rev-parse"}))
        if allowlist_text is not None:
            (Path(tmp) / "vuoro-cloud.held-allowlist.json").write_text(json.dumps(
                {"ok": True, "rc": 0, "stdout": allowlist_text, "stderr": "", "observed_at": T,
                 "evidence": "git show"}))
        report = replay(["vuoro-cloud"], directory=Path(tmp))
    return report, by_id(report)["vuoro-cloud"]


class HeldWorkspaceAllowlistTests(unittest.TestCase):
    def gate(self, env):
        return gate_of(estate.derive_vuoro_cloud_gate, env)

    def test_repo_allowlist_matches_schema_and_parser(self):
        doc = json.loads(ALLOWLIST_TEXT)
        self.assertEqual(schema_check.validate(doc, ALLOWLIST_SCHEMA), [])
        parsed = estate.parse_held_allowlist(ALLOWLIST_TEXT)
        self.assertEqual({w: e["slug"] for w, e in parsed.items()}, HELD)
        for entry in parsed.values():
            self.assertIs(entry["expected_maintenance_mode"], True)
            self.assertIs(entry["expected_read_only"], True)
            self.assertEqual(entry["expected_state"], "READY")
            self.assertTrue(entry["retire_blocked_by"])

    def test_allowlisted_and_matching_is_held_by_design_not_a_hold(self):
        workspaces = [served(w) for w in HELD]
        env = with_tenants(workspaces)
        gate = self.gate(env)
        self.assertEqual(gate["value"]["gate"], "none")
        self.assertIn("held-by-design: 01M3CA7V972W3HQSYWBG7V6JBB (isolation-proof, test workspace held by design",
                      gate["value"]["detail"])
        self.assertEqual(len([n for n in gate["value"]["notes"] if n.startswith("held-by-design")]), 4)
        # Evidence is kept in full: every served id is still in held.tenants_in_maintenance.
        self.assertEqual(len(env["held"]["tenants_in_maintenance"]["value"]), 4)
        self.assertEqual(env["held"]["tenant_hold_review"]["value"]["blocking"], [])
        self.assertEqual(recovery_of(env)["value"]["class"], "image-revert")

    def test_served_read_only_must_match_when_present(self):
        wid = "01M43WESAQZQB85189TCYRZCVG"
        self.assertEqual(self.gate(with_tenants([served(wid, read_only=True)]))["value"]["gate"], "none")
        self.assertEqual(self.gate(with_tenants([served(wid, read_only=False)]))["value"]["gate"], "holds")

    def test_allowlisted_but_deviating_still_holds(self):
        wid = "01M3CA7V972W3HQSYWBG7V6JBB"
        for fields in ({"maintenance_mode": False}, {"state": "MIGRATING"}, {"state": "MAINTENANCE"},
                       {"active_migration_id": "mig-1"}, {"read_only": False}, {"maintenance_mode": "yes"},
                       {"maintenance_mode": None}, {"state": None}):
            with self.subTest(fields=fields):
                gate = self.gate(with_tenants([served(wid, **fields)]))
                self.assertEqual(gate["value"]["gate"], "holds")
                self.assertIn(f"tenants_in_maintenance=['{wid}", gate["value"]["detail"])
                self.assertIn(f"allowlist deviates, blocking: {wid} (isolation-proof)", gate["value"]["detail"])
                self.assertNotIn("held-by-design", gate["value"]["detail"])

    def test_non_listed_workspace_holds(self):
        gate = self.gate(with_tenants([served(UNLISTED)]))
        self.assertEqual(gate["value"]["gate"], "holds")
        self.assertIn(UNLISTED, gate["value"]["detail"])

    def test_mixed_blocks_only_on_the_unlisted_and_names_the_rest(self):
        workspaces = [served(w) for w in HELD] + [served(UNLISTED, state="MAINTENANCE")]
        gate = self.gate(with_tenants(workspaces))
        detail = gate["value"]["detail"]
        self.assertEqual(gate["value"]["gate"], "holds")
        held_part = detail.split("; held-by-design")[0]
        self.assertIn(UNLISTED, held_part)
        for wid in HELD:
            self.assertNotIn(wid, held_part)
            self.assertIn(f"held-by-design: {wid} ({HELD[wid]}", detail)

    def test_stale_entry_is_signalled(self):
        present = ["01M3CA7V972W3HQSYWBG7V6JBB", "01M43WESAQZQB85189TCYRZCVG"]
        env = with_tenants([served(w) for w in present])
        review = env["held"]["tenant_hold_review"]["value"]
        self.assertEqual({e["id"] for e in review["allowlist_stale"]},
                         {"01M14W25EYKCEX0BTYK1WHJAAK", "01M4H11J5G9RA2DC0XHXRV7VC0"})
        gate = self.gate(env)
        self.assertEqual(gate["value"]["gate"], "none")
        self.assertIn("allowlist_stale: 01M14W25EYKCEX0BTYK1WHJAAK (blocker12-canary)", gate["value"]["detail"])
        self.assertIn(estate.HELD_ALLOWLIST_REL, gate["value"]["detail"])
        # No maintenance at all: every entry is stale, nothing blocks.
        empty = self.gate(with_tenants([]))
        self.assertEqual(empty["value"]["gate"], "none")
        self.assertIn("allowlist_stale", empty["value"]["detail"])

    def test_unusable_allowlist_exempts_nothing(self):
        doc = json.loads(ALLOWLIST_TEXT)
        broken = {
            "duplicate id": {**doc, "entries": doc["entries"] + doc["entries"][:1]},
            "maintenance false": {**doc, "entries": [{**doc["entries"][0], "expected_maintenance_mode": False}]},
            "bad ulid": {**doc, "entries": [{**doc["entries"][0], "workspace_id": "ws1"}]},
            "no reviewer": {**doc, "entries": [{**doc["entries"][0], "reviewer": ""}]},
            "no blockers": {**doc, "entries": [{**doc["entries"][0], "retire_blocked_by": []}]},
            "wrong schema": {**doc, "schema_version": "v0"},
        }
        for name, bad in broken.items():
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    estate.parse_held_allowlist(json.dumps(bad))
                gate = self.gate(with_tenants([served(w) for w in HELD], json.dumps(bad)))
                self.assertEqual(gate["value"]["gate"], "holds")
                self.assertIn("allowlist unusable, nothing exempted", gate["value"]["detail"])

    def test_missing_or_inconsistent_review_blocks_every_tenant_hold(self):
        env = with_tenants([served(w) for w in HELD])
        env["held"]["tenant_hold_review"] = u("not derived")
        self.assertEqual(self.gate(env)["value"]["gate"], "holds")
        env = with_tenants([served(w) for w in HELD])
        env["held"]["tenants_in_maintenance"]["value"].append(UNLISTED)  # review no longer covers it
        self.assertEqual(self.gate(env)["value"]["gate"], "holds")

    def test_replayed_collection_reads_allowlist_from_origin_main(self):
        report, env = replay_cloud([served(w) for w in HELD])
        self.assertEqual(schema_check.validate(report, SCHEMA), [])
        doc = env["document"]["held_workspace_allowlist"]
        self.assertEqual(doc["status"], "known")
        self.assertIn(f"origin/main({AGENTOPS_MAIN[:12]}):{estate.HELD_ALLOWLIST_REL}", doc["evidence"])
        self.assertEqual(len(env["held"]["tenants_in_maintenance"]["value"]), 4)
        self.assertEqual(len(env["held"]["tenant_hold_review"]["value"]["held_by_design"]), 4)
        _, missing = replay_cloud([served(w) for w in HELD], allowlist_text=None)
        self.assertEqual(missing["document"]["held_workspace_allowlist"]["status"], "unknown")
        self.assertEqual(len(missing["held"]["tenant_hold_review"]["value"]["blocking"]), 4)

    def test_stale_local_origin_main_exempts_nothing(self):
        _, env = replay_cloud([served(w) for w in HELD], local_main="f" * 40)
        doc = env["document"]["held_workspace_allowlist"]
        self.assertEqual(doc["status"], "unknown")
        self.assertIn("behind the remote", doc["reason"])
        self.assertEqual(len(env["held"]["tenant_hold_review"]["value"]["blocking"]), 4)

    def test_served_null_read_only_and_duplicate_ids_block(self):
        wid = "01M43WESAQZQB85189TCYRZCVG"
        self.assertEqual(self.gate(with_tenants([served(wid, read_only=None)]))["value"]["gate"], "holds")
        gate = self.gate(with_tenants([served(wid), served(wid, state="MIGRATING")]))
        self.assertEqual(gate["value"]["gate"], "holds")
        self.assertIn("state=MIGRATING", gate["value"]["detail"].split("; held-by-design")[0])

    def test_allowlist_rejects_unknown_keys_and_non_ready_state(self):
        doc = json.loads(ALLOWLIST_TEXT)
        for change in ({"expected_state": "MIGRATING"}, {"exempt_everything": True}):
            with self.subTest(change=change):
                bad = {**doc, "entries": [{**doc["entries"][0], **change}]}
                self.assertNotEqual(schema_check.validate(bad, ALLOWLIST_SCHEMA), [])
                with self.assertRaises(ValueError):
                    estate.parse_held_allowlist(json.dumps(bad))

    def test_notes_stay_with_the_holds_and_none_gates(self):
        env = with_tenants([served(w) for w in HELD])
        env["running"]["tenant_runtime_pin"] = k("sha256:" + "3" * 64)
        gate = self.gate(env)
        self.assertEqual(gate["value"]["gate"], "tenant-runtime-pin")
        self.assertNotIn("held-by-design", gate["value"]["detail"])
        self.assertNotIn("notes", gate["value"])

    def test_malformed_route_data_is_unknown_never_a_pass(self):
        for workspaces in ("x", ["01M3CA7V972W3HQSYWBG7V6JBB"], [{"state": "READY"}], [None]):
            with self.subTest(workspaces=workspaces):
                report, env = replay_cloud(workspaces)
                self.assertEqual(schema_check.validate(report, SCHEMA), [])
                self.assertEqual(env["held"]["tenants_in_maintenance"]["status"], "unknown")
                self.assertEqual(env["held"]["tenant_hold_review"]["status"], "unknown")
                full = cloud_full_env()
                full["held"].update(tenants_in_maintenance=env["held"]["tenants_in_maintenance"],
                                    tenant_hold_review=env["held"]["tenant_hold_review"])
                gate = self.gate(full)
                self.assertEqual(gate["status"], "unknown")
                self.assertIn("holds", gate["reason"])


class HostDerivationTests(unittest.TestCase):
    def current(self, host="devbox"):
        env = env_copy(host)
        env["running"]["agentops_head"] = k(env["desired"]["agentops_main_sha"]["value"])
        if host == "workstation":
            env["running"]["maintenance_health"] = k({"status": "healthy", "jobs": {}})
        if host == "devbox":
            env["held"]["inbox_launches_disabled"] = k(False)
        return env

    def test_current_host_with_declared_empty_holds_is_none(self):
        env = self.current()
        gate = gate_of(estate.derive_host_gate, env)
        self.assertEqual(gate["value"]["gate"], "none")
        env["held"]["inbox_launches_disabled"] = k(True)
        self.assertEqual(gate_of(estate.derive_host_gate, env)["value"]["gate"], "holds")

    def test_observed_inbox_policy_controls_hold_without_claiming_qualification(self):
        for enabled in (True, False, None, "false", 0):
            with self.subTest(enabled=enabled):
                def edit(fixture):
                    envelope = json.loads(fixture["stdout"])
                    envelope["inbox_launches_enabled"] = enabled
                    envelope["agentops_head"] = env_copy("devbox")["desired"]["agentops_main_sha"]["value"]
                    fixture["stdout"] = json.dumps(envelope)
                env = by_id(replay_edited(["devbox"], {"devbox.ssh.json": edit}))["devbox"]
                self.assertEqual(schema_check.validate(replay_edited(
                    ["devbox"], {"devbox.ssh.json": edit}), SCHEMA), [])
                hold = env["held"]["inbox_launches_disabled"]
                gate = env["gate"]["next_blocking_gate"]
                self.assertEqual(env["held"]["declared_host_holds"]["value"], [])
                self.assertEqual(env["usable"]["served_doctor"]["value"]["status"], "ok")
                if isinstance(enabled, bool):
                    self.assertEqual(hold["value"], not enabled)
                    self.assertEqual(gate["value"]["gate"], "none" if enabled else "holds")
                    if enabled:
                        self.assertIn("inbox launch qualification is not evaluated", gate["value"]["detail"])
                else:
                    self.assertEqual(hold["status"], "unknown")
                    self.assertEqual(gate["status"], "unknown")
                self.assertTrue(hold["evidence"].startswith("observed on host:"))

    def test_devbox_probe_uses_system_owned_policy_not_retired_user_copy(self):
        expected = "/etc/agentops/host-adapter/policy.json"
        self.assertEqual(estate.HOSTS["devbox"]["inbox_policy"], expected)
        env = by_id(replay_edited(["devbox"], {}))["devbox"]
        self.assertIn(expected, env["held"]["inbox_launches_disabled"]["evidence"])
        self.assertNotIn("~/.config/agentops/host-adapter/policy.json",
                         env["held"]["inbox_launches_disabled"]["evidence"])

    def test_remote_policy_probe_emits_only_boolean_or_null(self):
        code = estate._DEVBOX_SCRIPT.split("<<'PY_POLICY'\n", 1)[1].split("\nPY_POLICY", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "policy.json"
            for body, expected in ((None, "null"), ("broken", "null"),
                                   ('{"launches_enabled":false,"private":"do-not-emit"}', "false"),
                                   ('{"launches_enabled":true,"private":"do-not-emit"}', "true"),
                                   ('{"launches_enabled":"false"}', "null"), ('{}', "null")):
                with self.subTest(body=body):
                    if body is not None:
                        policy.write_text(body)
                    result = subprocess.run([sys.executable, "-c", code.replace("{inbox_policy}", str(policy))],
                                            capture_output=True, text=True, check=True)
                    self.assertEqual(result.stdout, expected)
                    self.assertEqual(result.stderr, "")

    def test_failed_ssh_leaves_observed_hold_unknown(self):
        def edit(fixture):
            fixture.update(ok=False, stdout="", error="ssh unavailable")
        env = by_id(replay_edited(["devbox"], {"devbox.ssh.json": edit}))["devbox"]
        self.assertEqual(env["held"]["inbox_launches_disabled"]["status"], "unknown")
        self.assertIn("ssh unavailable", env["held"]["inbox_launches_disabled"]["reason"])

    def test_historical_missing_policy_is_unknown_when_host_otherwise_current(self):
        env = self.current()
        env["held"]["inbox_launches_disabled"] = env_copy("devbox")["held"]["inbox_launches_disabled"]
        self.assertEqual(gate_of(estate.derive_host_gate, env)["status"], "unknown")

    def test_workstation_needs_no_inbox_adapter(self):
        env = self.current("workstation")
        self.assertNotIn("inbox_launches_disabled", env["held"])
        self.assertEqual(gate_of(estate.derive_host_gate, env)["value"]["gate"], "none")

    def test_undeclared_holds_stop_the_gate(self):
        env = self.current()
        env["held"]["declared_host_holds"] = u("the environment record declares no `holds` field")
        gate = gate_of(estate.derive_host_gate, env)
        self.assertEqual(gate["status"], "unknown")
        self.assertIn("'holds'", gate["reason"])

    def test_incompatible_client_is_forward_fix(self):
        env = self.current()
        env["usable"]["served_doctor"]["value"].update(status="error", compatible=False)
        result = estate.derive_host_gate(env)
        self.assertEqual(result["recovery_class"]["value"]["class"], "forward-fix-or-restore")
        self.assertEqual(result["next_blocking_gate"]["value"]["gate"], "served-doctor")

    def test_declared_holds_make_host_holds_known(self):
        def with_holds(holds):
            def edit(fixture):
                record = json.loads(fixture["stdout"])
                record["holds"] = holds
                fixture["stdout"] = json.dumps(record)
            return by_id(replay_edited(["workstation"], {"workstation.environment_record.json": edit}))["workstation"]

        clear = with_holds([])
        self.assertEqual(clear["held"]["declared_host_holds"]["value"], [])
        self.assertEqual(clear["gate"]["next_blocking_gate"]["status"], "unknown")
        self.assertIn("maintenance-health", clear["gate"]["next_blocking_gate"]["reason"])
        held = with_holds([{"id": "out-of-dispatch", "reason": "kernel upgrade"}])
        self.assertEqual(held["held"]["declared_host_holds"]["value"], ["out-of-dispatch"])
        self.assertEqual(held["gate"]["next_blocking_gate"]["value"]["gate"], "holds")

    def test_malformed_holds_are_unknown_not_a_crash(self):
        for bad in (["x"], [{"id": "a"}], [{"id": "Bad Id", "reason": "r"}], "none", [None]):
            with self.subTest(holds=bad):
                def edit(fixture, bad=bad):
                    record = json.loads(fixture["stdout"])
                    record["holds"] = bad
                    fixture["stdout"] = json.dumps(record)
                report = replay_edited(["workstation"], {"workstation.environment_record.json": edit})
                self.assertEqual(schema_check.validate(report, SCHEMA), [])
                env = by_id(report)["workstation"]
                self.assertEqual(env["held"]["declared_host_holds"]["status"], "unknown")
                self.assertIn("malformed", env["held"]["declared_host_holds"]["reason"])
                gate = env["gate"]["next_blocking_gate"]
                self.assertEqual(gate["status"], "unknown")
                self.assertIn("'holds'", gate["reason"])

    def test_profile_revision_drift_blocks_on_both_hosts(self):
        for host in ("workstation", "devbox"):
            with self.subTest(host=host):
                env = self.current(host)
                env["running"]["installed_profile"]["value"]["revision"] = 1
                self.assertEqual(gate_of(estate.derive_host_gate, env)["value"]["gate"], "client-profile")


class FakeProbe(estate.Probe):
    def __init__(self, answers):
        super().__init__()
        self.answers = answers

    def run(self, key, argv, **kwargs):
        stdout = self.answers.get(key)
        if stdout is None:
            return {"ok": False, "error": "nope", "evidence": key, "observed_at": None}
        return {"ok": True, "rc": 0, "stdout": stdout, "stderr": "", "evidence": key, "observed_at": T}


class FreshnessTests(unittest.TestCase):
    def test_behind_remote_uses_fetch_time(self):
        probe = FakeProbe({"r.local": "a" * 40 + "\n",
                           "r.fetch-time": "reflog=origin/main@{2026-10-01T10:00:00+03:00}\n"})
        remote = estate.known("b" * 40, "live-api", "ls-remote", "2026-10-14T12:00:00Z")
        _, current, at = estate.ref_current(probe, "r", Path("/x"), "origin/main", remote)
        self.assertIs(current["value"], False)
        self.assertEqual(at, "2026-10-01T07:00:00Z")

    def test_fetch_head_newer_than_reflog_wins(self):
        probe = FakeProbe({"f": "reflog=origin/main@{2026-10-01T10:00:00+00:00}\nfetch_head_mtime=1791990448\n"})
        self.assertEqual(estate.ref_fetch_time(probe, "f", Path("/x"), "origin/main"), "2026-10-14T15:07:28Z")

    def test_equal_to_remote_uses_ls_remote_time(self):
        probe = FakeProbe({"r.local": "a" * 40 + "\n"})
        remote = estate.known("a" * 40, "live-api", "ls-remote", "2026-10-14T12:00:00Z")
        _, current, at = estate.ref_current(probe, "r", Path("/x"), "origin/main", remote)
        self.assertIs(current["value"], True)
        self.assertEqual(at, "2026-10-14T12:00:00Z")

    def test_ls_remote_failure_is_unknown_not_dropped(self):
        probe = FakeProbe({"r.local": "a" * 40 + "\n"})
        _, current, _ = estate.ref_current(probe, "r", Path("/x"), "origin/main", u("network down"))
        self.assertEqual(current["status"], "unknown")
        self.assertIn("network down", current["reason"])

    def test_saved_report_renders_an_age_warning(self):
        report = {"generated_at": "2026-10-14T10:00:00Z"}
        text = estate.report_age_warning(report, now=datetime(2026, 10, 14, 13, 30, tzinfo=UTC))
        self.assertIn("3h 30m ago", text)


class CloudWorkspaceHandshakeTests(unittest.TestCase):
    def test_profile_credential_is_resolved_and_whitespace_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = "fake-workspace-token-1234567890"
            credential = root / "credential"
            profile = root / "profile.json"
            profile.write_text(json.dumps({"credential_ref": f"file:{credential}"}))
            credential.write_text(secret)
            credential.chmod(0o600)
            token, reason = estate._workspace_credential(profile)
            self.assertEqual(token, secret)
            self.assertIsNone(reason)
            credential.write_text("  \n")
            token, reason = estate._workspace_credential(profile)
            self.assertIsNone(token)
            self.assertIn("whitespace", reason)
            credential.unlink()
            token, reason = estate._workspace_credential(profile)
            self.assertIsNone(token)
            self.assertIn("unreadable", reason)
            profile.write_text(json.dumps({"credential_ref": "env:NOT_ALLOWED"}))
            token, reason = estate._workspace_credential(profile)
            self.assertIsNone(token)
            self.assertIn("no workspace credential designated", reason)

    def test_observed_handshake_never_contains_credential(self):
        secret = "fake-workspace-token-1234567890"

        class Probe(estate.Probe):
            def http(self, key, url, **kwargs):
                self.sent = kwargs.get("secret_headers")
                return {"ok": True, "status": 200,
                        "body": json.dumps({"environment": {"id": "vuoro-cloud-ws-01m3abjs1qw0"},
                                            "compatibility": {"state": "compatible",
                                                               "domains": {"work": {"state": "compatible"}}}}),
                        "evidence": "GET handshake -H 'Authorization: [REDACTED]'",
                        "observed_at": T}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            credential, profile = root / "read-token", root / "profile.json"
            credential.write_text(secret)
            credential.chmod(0o600)
            profile.write_text(json.dumps({"credential_ref": f"file:{credential}"}))
            probe = Probe()
            fact = estate._cloud_handshake_fact(probe, profile, "https://api.vuoro.cloud")
            self.assertEqual(probe.sent, {"Authorization": f"Bearer {secret}"})
            self.assertEqual(fact["status"], "known")
            self.assertNotIn(secret, json.dumps(fact))

    def test_gateway_errors_and_timeouts_are_unknown(self):
        class Probe(estate.Probe):
            def __init__(self, result):
                super().__init__()
                self.result = result

            def http(self, key, url, **kwargs):
                return self.result

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            credential, profile = root / "credential", root / "profile.json"
            credential.write_text("fixture-token")
            credential.chmod(0o600)
            profile.write_text(json.dumps({"credential_ref": f"file:{credential}"}))
            for result in ({"ok": False, "status": 401, "error": "HTTP 401", "evidence": "GET"},
                           {"ok": False, "status": 403, "error": "HTTP 403", "evidence": "GET"},
                           {"ok": False, "status": None, "error": "unreachable: timed out", "evidence": "GET"}):
                with self.subTest(result=result):
                    fact = estate._cloud_handshake_fact(Probe(result), profile,
                                                        "https://api.vuoro.cloud")
                    self.assertEqual(fact["status"], "unknown")
                    self.assertIn("was not observed", fact["reason"])

    def test_replay_handshake_does_not_read_profile_or_credential(self):
        payload = {"environment": {"id": "vuoro-cloud-ws-01m3abjs1qw0", "name": "cloud"},
                   "compatibility": {"state": "compatible", "domains": {"work": {"state": "compatible"}}}}
        result = {"ok": True, "status": 200, "body": json.dumps(payload),
                  "evidence": "GET handshake", "observed_at": T}
        with tempfile.TemporaryDirectory() as tmp:
            fixture_dir = Path(tmp) / "fixtures"
            fixture_dir.mkdir()
            (fixture_dir / "vuoro-cloud.handshake.json").write_text(json.dumps(result))
            probe = estate.Probe(replay=fixture_dir)
            fact = estate._cloud_handshake_fact(probe, Path("/must/not/be/read"),
                                                "https://api.vuoro.cloud")
            self.assertEqual(fact["status"], "known")
            self.assertEqual(fact["value"]["environment"], "vuoro-cloud-ws-01m3abjs1qw0")
            self.assertEqual(fact["value"]["domains"]["work"]["state"], "compatible")


# An independent secret detector: it must not share logic with estate.redact().
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_DSN = re.compile(r"\b[A-Za-z0-9_.-]+:[^@\s/:\"']{3,}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SECRET_KEYS = re.compile(r"\"(password|passwd|secret|token|api_key|apikey|access_token|private_key)\"\s*:\s*\"([^\"]+)\"",
                          re.I)
_TOKEN = re.compile(r"[A-Za-z0-9+/_=-]{24,}")


def _entropy(text):
    counts = Counter(text)
    return -sum(c / len(text) * math.log2(c / len(text)) for c in counts.values())


def find_secrets(text):
    hits = [m.group(0) for m in _JWT.finditer(text)]
    hits += [m.group(0) for m in _DSN.finditer(text)]
    hits += [m.group(0) for m in _SECRET_KEYS.finditer(text) if "REDACTED" not in m.group(2)]
    for match in _TOKEN.finditer(text):
        token = match.group(0)
        if re.fullmatch(r"[0-9a-f]+", token) or re.fullmatch(r"[a-z0-9-]+", token):
            continue  # hex shas/digests and lower-case slugs (names, uids)
        if re.fullmatch(r"[A-Za-z0-9_-]+", token) and "_" in token and not re.search(r"\d{3}", token):
            continue  # identifiers such as SPRINTCTL_VUORO_PROFILE or dotted op names
        if (re.search(r"[A-Z]", token) and re.search(r"[a-z]", token) and re.search(r"\d", token)
                and _entropy(token) > 4.2):
            hits.append(token)
    return hits


class SecretTests(unittest.TestCase):
    def test_detector_catches_planted_secrets(self):
        # Planted, fake values; the JWT is assembled at runtime so no literal token is committed.
        fake_jwt = ".".join(["eyJ" + "hbGciOiJub25lIn0", "eyJ" + "zdWIiOiJmYWtlIn0", "abcDEF123456"])
        planted = ['"password": "hunter2-hunter2"', fake_jwt,
                   "app:s3cretpw@db.example.com", "Zx9Qw7Lm3Rt8Yp2Kd6Vn4Bh1Jc5Gf0Ts"]
        for secret in planted:
            with self.subTest(secret=secret):
                self.assertTrue(find_secrets(secret))

    def test_fixtures_carry_no_credentials(self):
        for path in sorted(FIXTURES.iterdir()):
            with self.subTest(path=path.name):
                self.assertEqual(find_secrets(path.read_text()), [])


class ControllerPinObservationTests(unittest.TestCase):
    def setUp(self):
        self.digest = "sha256:" + "a" * 64
        self.manifest = {"schema_version": "vuoro-controller-manifest-loaded/v1",
                         "manifest_sha256": "sha256:" + "b" * 64,
                         "tenant_schema_preferred": 4}
        self.pin = {"schema_version": "vuoro-controller-runtime-pin-loaded/v1",
                    "manifest_sha256": self.manifest["manifest_sha256"], "digest": self.digest}
        self.pod = "vuoro-tenant-controller-test"
        self.pod_json = {"metadata": {"name": self.pod, "uid": "pod-uid",
                                     "labels": {"app.kubernetes.io/name": "vuoro-tenant-controller"},
                                     "ownerReferences": [{"kind": "ReplicaSet", "uid": "rs-uid", "controller": True}]},
                         "status": {"phase": "Running", "containerStatuses": [
                             {"name": "controller", "ready": True, "containerID": "containerd://one",
                              "imageID": "repo@" + self.digest, "restartCount": 0,
                              "state": {"running": {"startedAt": "2026-12-07T12:00:00Z"}}}]}}

    def test_receipt_filter(self):
        lines = lambda *rows: "\n".join(json.dumps(row) for row in rows)
        self.assertEqual(estate._controller_pin_receipt("private log\n" + lines(self.manifest, self.pin)), self.digest)
        for rows in [(self.manifest,), (self.pin,), (self.manifest, self.pin, self.pin),
                     (self.manifest, self.pin | {"digest": "latest"}),
                     (self.manifest, self.pin | {"manifest_sha256": self.digest}),
                     (self.manifest, self.pin | {"extra": "private"})]:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                estate._controller_pin_receipt(lines(*rows))

    def test_observation_requires_stable_controller_identity(self):
        import copy
        result = lambda value: {"ok": True, "stdout": json.dumps(value), "evidence": "test", "observed_at": "now"}
        running = {"pod_images": k([{"pod": self.pod, "container": "controller", "ready": True, "phase": "Running"}])}
        for churn in (False, True):
            updated = copy.deepcopy(self.pod_json)
            if churn:
                updated["status"]["containerStatuses"][0]["containerID"] = "containerd://two"
            probe = mock.Mock()
            probe.cloud_controller_pin_receipt.return_value = result(self.digest)
            with mock.patch.object(estate, "kget", side_effect=[result(self.pod_json), result(updated)]):
                fact = estate._observe_controller_pin(probe, Path("/tmp/config"), "vuoro-system", running)
            self.assertEqual(estate.is_known(fact), not churn)
            if not churn:
                self.assertEqual(fact["value"], self.digest)
            else:
                self.assertIn("changed", fact["reason"])

    def test_failed_log_probe_never_retains_log_contents(self):
        proc = mock.Mock(returncode=1, stdout="private log", stderr="private error")
        with mock.patch.object(estate, "_run_child", return_value=proc):
            result = estate.Probe().cloud_controller_pin_receipt("test", Path("/tmp/config"), "vuoro-system", self.pod)
        self.assertFalse(result["ok"])
        self.assertNotIn("private", json.dumps(result))


class ReportLimitTests(unittest.TestCase):
    def test_a_timeout_also_ends_what_the_child_started(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "pid"
            result = estate.Probe().run("held", ["bash", "-c", f"sleep 30 & echo $! > {pid_file}; wait"],
                                        timeout=1)
            self.assertEqual(result["error"], "timed out after 1s")
            pid = int(pid_file.read_text())
            for _ in range(50):
                try:
                    os.kill(pid, 0)
                    if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                        return
                except (ProcessLookupError, FileNotFoundError):
                    return
                time.sleep(0.1)
            os.kill(pid, 9)
            self.fail("the background child outlived the timeout")

    def test_a_trickling_server_is_cut_by_the_wall_clock(self):
        class Trickle(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(500 if self.path == "/error" else 200)
                self.end_headers()
                try:
                    for _ in range(40):
                        self.wfile.write(b"x")
                        time.sleep(0.25)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Trickle)
        server.daemon_threads = True
        server.block_on_close = False
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for path in ("/ok", "/error"):
            with self.subTest(path=path):
                started = time.monotonic()
                result = estate.Probe(limit_seconds=30).http(
                    "web", f"http://127.0.0.1:{server.server_port}{path}", timeout=1)
                self.assertLess(time.monotonic() - started, 5)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], "unreachable: timed out after 1s")

    def test_stop_ends_running_probes_and_starts_no_more(self):
        probe = estate.Probe(limit_seconds=60)
        results = []
        worker = threading.Thread(target=lambda: results.append(probe.run("slow", ["sleep", "30"])))
        worker.start()
        while not probe._children:
            time.sleep(0.01)
        probe.stop()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertFalse(results[0]["ok"])
        self.assertIn("not probed", probe.run("later", ["true"])["error"])

    def test_a_slow_probe_is_cut_at_the_report_limit_and_later_ones_are_not_run(self):
        probe = estate.Probe(limit_seconds=1)
        started = time.monotonic()
        slow = probe.run("slow", ["sleep", "30"], timeout=120)
        with mock.patch.object(estate, "_run_child") as child, \
             mock.patch.object(estate.urllib.request, "build_opener") as opener:
            later = [probe.run("later", ["true"]), probe.http("web", "https://example.invalid/"),
                     probe.cloud_controller_pin_receipt("pin", Path("/x"), "ns", "pod")]
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("the report reached its 1s limit", slow["error"])
        self.assertFalse(slow["ok"] or any(r["ok"] for r in later))
        self.assertIn("not probed", later[0]["error"])
        self.assertIn("not probed", later[1]["error"])
        opener.assert_not_called()
        child.assert_not_called()

    def test_the_default_limit_is_below_the_mcp_timeout(self):
        self.assertLess(estate.REPORT_LIMIT_SECONDS, 110)

    def test_limit_must_be_a_positive_number(self):
        for value in ("0", "-1", "nan", "inf", "x"):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err, self.assertRaises(SystemExit):
                estate.main(["--limit", value])
            self.assertIn("argument --limit", err.getvalue())


class SafetyAndHelperTests(unittest.TestCase):
    def test_redaction(self):
        raw = ("Authorization: Bearer abcdef0123456789 vuo_operator_abcdefgh "
               "postgresql://u:p@h/db https://x/cb?access_token=tok123&x=1 "
               "export DB_PASSWORD=hunter2 VUORO_TOKEN=abc host=h user=u password=pw42 ghp_" + "a" * 30)
        text = estate.redact(raw)
        for secret in ("abcdef0123456789", "vuo_operator_abcdefgh", "u:p@h", "tok123", "hunter2", "=abc ",
                       "pw42", "a" * 30):
            self.assertNotIn(secret, text)

    def test_json_credential_keys_are_redacted(self):
        doc = {"password": "hunter2", "db_password": "pw", "client_secret": "cs", "access_token": "at",
               "api_key": "ak", "privateKey": "pk", "Authorization": "Basic xyz", "nested": {"token": "t1"}}
        text = estate.redact(json.dumps(doc))
        parsed = json.loads(text)
        for value in ("hunter2", "\"pw\"", "\"cs\"", "\"at\"", "\"ak\"", "\"pk\"", "Basic xyz", "\"t1\""):
            self.assertNotIn(value, text)
        self.assertEqual(parsed["nested"]["token"], "[REDACTED]")

    def test_json_redaction_keeps_references_and_non_strings(self):
        doc = {"credential_ref": "file:~/.config/x", "secretName": "vuoro-identities", "token_file": "/p",
               "credential_resolved": True, "tokens": 3, "authenticated_actor": "workstation-vuoro"}
        self.assertEqual(json.loads(estate.redact(json.dumps(doc))), doc)

    def test_guard_redactions_survive_re_emission(self):
        first = estate.guard_report({"a": "token Zx9Qw7Lm3Rt8Yp2Kd6Vn4Bh1Jc5Gf0Ts", "b": "ok"})
        self.assertEqual(first["guard_redactions"], ["$.a"])
        again = estate.guard_report(json.loads(json.dumps(first)))
        self.assertEqual(again["guard_redactions"], ["$.a"])
        again["c"] = "user:hunter22@db.example.com"
        self.assertEqual(estate.guard_report(again)["guard_redactions"], ["$.a", "$.c"])

    def test_from_preserves_guard_redactions(self):
        saved = replay(["devbox"])
        saved["environments"][0]["desired"]["environment_record"]["evidence"] = "Zx9Qw7Lm3Rt8Yp2Kd6Vn4Bh1Jc5Gf0Ts"
        saved = estate.guard_report(saved)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump(saved, handle)
        done = subprocess.run([str(ROOT / "bin/agentops"), "estate", "status", "--from", handle.name, "--json"],
                              capture_output=True, text=True, check=True)
        Path(handle.name).unlink()
        report = json.loads(done.stdout)
        self.assertEqual(report["guard_redactions"], saved["guard_redactions"])
        self.assertEqual(schema_check.validate(report, SCHEMA), [])

    def _from_json(self, saved, *extra):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump(saved, handle)
        done = subprocess.run([str(ROOT / "bin/agentops"), "estate", "status", "--from", handle.name,
                               "--json", *extra], capture_output=True, text=True, check=True)
        Path(handle.name).unlink()
        return done.stdout

    def test_untrusted_earlier_redactions_are_never_emitted(self):
        token = "ghp_" + "ABCDEFGHIJ" + "0123456789" + "abcdefghij" + "0123456789"  # fake, assembled
        path_shaped_secret = "$.Zx9Qw7Lm3Rt8Yp2Kd6Vn4Bh1Jc5Gf0Ts"
        saved = replay(["devbox"])
        saved["x"] = estate.GUARD_PLACEHOLDER
        saved["guard_redactions"] = ["$.x", token, 5, "$.x", path_shaped_secret, "$.y z", {"p": 1}]
        out = self._from_json(saved)
        self.assertNotIn(token, out)
        self.assertNotIn("Zx9Qw7Lm3Rt8Yp2Kd6Vn4Bh1Jc5Gf0Ts", out)
        self.assertEqual(json.loads(out)["guard_redactions"], ["$.x"])

    def test_smuggled_path_segments_are_dropped(self):
        smuggle = "$." + "Zx9QwErTy7UiOpAs" + "." + "DfGh2JkLmNbVcX4z"  # fake, assembled at runtime
        saved = replay(["devbox"])
        saved["guard_redactions"] = [smuggle]
        out = self._from_json(saved)
        self.assertNotIn("DfGh2JkLmNbVcX4z", out)
        self.assertNotIn("guard_redactions", json.loads(out))

    def test_from_keeps_genuine_placeholder_path_and_drops_non_placeholder(self):
        saved = replay(["devbox"])
        saved["environments"][0]["desired"]["environment_record"]["evidence"] = estate.GUARD_PLACEHOLDER
        genuine = "$.environments[0].desired.environment_record.evidence"
        saved["guard_redactions"] = [genuine, "$.generator.tool", "$.environments[9].x", genuine]
        out = json.loads(self._from_json(saved))
        self.assertEqual(out["guard_redactions"], [genuine])

    def test_secret_dict_keys_are_replaced(self):
        token = "ghp_" + "ABCDEFGHIJ" + "0123456789" + "abcdefghij" + "0123456789"  # fake, assembled
        token2 = "ghp_" + "KLMNOPQRST" + "0123456789" + "abcdefghij" + "0123456789"
        saved = replay(["devbox"])
        saved[token] = "top"
        saved["generator"][token2] = {"nested": "x"}
        saved["generator"][estate.GUARD_PLACEHOLDER + "#1"] = "sibling"
        out = self._from_json(saved)
        self.assertNotIn(token, out)
        self.assertNotIn(token2, out)
        report = json.loads(out)
        ph = estate.GUARD_PLACEHOLDER
        self.assertEqual(report[ph + "#1"], ph)
        self.assertEqual(report["generator"][ph + "#1"], "sibling")
        self.assertEqual(report["generator"][ph + "#2"], ph)
        self.assertIn(f'$["{ph}#1"]', report["guard_redactions"])
        self.assertIn(f'$.generator["{ph}#2"]', report["guard_redactions"])
        self.assertEqual(json.loads(self._from_json(report))["guard_redactions"], report["guard_redactions"])

    def test_redaction_under_dotted_key_round_trips(self):
        saved = replay(["devbox"])
        saved["labels"] = {"app.kubernetes.io/name": "Zx9Qw7Lm3Rt8Yp2Kd6Vn4Bh1Jc5Gf0Ts", 'we"ird]': "ok"}
        first = estate.guard_report(saved)
        path = '$.labels["app.kubernetes.io/name"]'
        self.assertEqual(first["guard_redactions"], [path])
        out = json.loads(self._from_json(first))
        self.assertEqual(out["guard_redactions"], [path])

    def test_quoted_segment_escaping_and_smuggling(self):
        saved = replay(["devbox"])
        saved["labels"] = {'a"]b.c': estate.GUARD_PLACEHOLDER, "k.v": "plain"}
        genuine = '$.labels["a\\"]b.c"]'
        saved["guard_redactions"] = [genuine, '$.labels["k.v"]', '$.labels["missing.key"]',
                                     '$.labels["a\\"]b.c"]["x"]', '$.labels["bad\\q"]', '$["labels"]x']
        self.assertEqual(json.loads(self._from_json(saved))["guard_redactions"], [genuine])

    def test_env_filter_remaps_redaction_paths(self):
        saved = replay()
        ids = [e["id"] for e in saved["environments"]]
        devbox = ids.index("devbox")
        saved["environments"][devbox]["desired"]["a"] = estate.GUARD_PLACEHOLDER
        saved["environments"][0]["desired"]["b"] = estate.GUARD_PLACEHOLDER
        saved["generator"]["tool"] = estate.GUARD_PLACEHOLDER
        saved["guard_redactions"] = [f"$.environments[{devbox}].desired.a", "$.environments[0].desired.b",
                                     "$.generator.tool"]
        report = json.loads(self._from_json(saved, "--env", "devbox"))
        self.assertEqual([e["id"] for e in report["environments"]], ["devbox"])
        self.assertEqual(report["guard_redactions"], ["$.environments[0].desired.a", "$.generator.tool"])
        self.assertEqual(estate.remap_guard_paths(["$.environments[2].x", "$.environments[1]"], [1, 2]),
                         ["$.environments[1].x", "$.environments[0]"])

    def test_emit_guard_fails_closed_per_field(self):
        report = {"a": {"evidence": "token Zx9Qw7Lm3Rt8Yp2Kd6Vn4Bh1Jc5Gf0Ts here", "ok": "sha256:" + "a" * 64},
                  "b": ["fine", "user:hunter22@db.example.com"]}
        clean = estate.guard_report(report)
        self.assertEqual(clean["a"]["evidence"], estate.GUARD_PLACEHOLDER)
        self.assertEqual(clean["a"]["ok"], report["a"]["ok"])
        self.assertEqual(clean["b"], ["fine", estate.GUARD_PLACEHOLDER])
        self.assertEqual(clean["guard_redactions"], ["$.a.evidence", "$.b[1]"])

    def test_live_report_needs_no_guard_redaction(self):
        self.assertNotIn("guard_redactions", estate.guard_report(replay()))

    def test_redaction_leaves_code_alone(self):
        for code in ("const token=readToken();", "if (secret=== null) {}", "let password=input.value"):
            with self.subTest(code=code):
                self.assertEqual(estate.redact(code), code)

    def test_kubectl_mutation_is_refused(self):
        probe = estate.Probe()
        for verb in ("apply", "patch", "delete", "scale", "annotate"):
            with self.assertRaises(ValueError):
                probe.run("x", ["kubectl", verb, "deploy/x"])

    def test_kubectl_names_are_validated_and_after_double_dash(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe = estate.Probe(replay=Path(tmp))
            for bad in ("--all-namespaces", "Bad_Name", "a" * 300, "x;rm"):
                with self.subTest(bad=bad):
                    result = estate.kget(probe, "k", Path("/kc"), "kustomizations", "flux-system", (bad,))
                    self.assertFalse(result["ok"])
                    self.assertIn("non-DNS-1123", result["error"])
        seen = []

        class Recorder(estate.Probe):
            def run(self, key, argv, **kwargs):
                seen.append(argv)
                return {"ok": False, "error": "x", "evidence": key, "observed_at": None}

        estate.kget(Recorder(), "k", Path("/kc"), "kustomizations", "flux-system", ("vuoro-shared",))
        self.assertEqual(seen[0][-2:], ["--", "vuoro-shared"])
        self.assertEqual(seen[0][:2], ["kubectl", "get"])

    def test_semver_selection_matches_flux_range(self):
        tags = ["v0.1.0-poc.9", "v0.1.0-poc.76", "v0.1.0-poc.75", "v0.2.0", "vuoro-service-v0.1.95"]
        eligible = sorted((t for t in tags if estate.semver_in_range(t, ">=0.1.0-0 <0.2.0-0")),
                          key=estate._semver_key)
        self.assertEqual(eligible, ["v0.1.0-poc.9", "v0.1.0-poc.75", "v0.1.0-poc.76"])

    def test_secret_headers_are_not_echoed(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe = estate.Probe(record=Path(tmp))
            result = probe.http("h", "http://127.0.0.1:9/never", secret_headers={"Authorization": "Bearer s3cr3t-value"},
                                timeout=1)
            self.assertNotIn("s3cr3t-value", json.dumps(result))
            self.assertNotIn("s3cr3t-value", (Path(tmp) / "h.json").read_text())


class CliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([str(ROOT / "bin/agentops"), *args], capture_output=True, text=True)

    def test_two_word_cli_replays_and_renders(self):
        done = self.run_cli("estate", "status", "--replay", str(FIXTURES), "--json", "--env", "vuoro-shared")
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(schema_check.validate(report, SCHEMA), [])
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            handle.write(done.stdout)
        rendered = self.run_cli("estate", "status", "--from", handle.name, "--all").stdout
        Path(handle.name).unlink()
        self.assertIn("## vuoro-shared (cluster)", rendered)
        self.assertIn("rendered from a saved report", rendered)

    def test_clear_cloud_brief_reports_unverified_workspace_access(self):
        env = cloud_full_env()
        env["usable"].update(handshake=u("HTTP 401"), catalog=u("HTTP 401"))
        env["gate"] = estate.derive_vuoro_cloud_gate(env)
        report = {"environments": [env], "generated_at": T}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "estate.json"
            path.write_text(json.dumps(report))
            done = self.run_cli("estate", "status", "--from", str(path), "--exit-code")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("gate none", done.stdout)
        self.assertIn("workspace access unverified", done.stdout)
        self.assertIn("next: agentops estate status --env vuoro-cloud --all", done.stdout)
        self.assertNotIn("running and usable", env["gate"]["next_blocking_gate"]["value"]["detail"])

    def test_from_json_carries_its_age(self):
        saved = self.run_cli("estate", "status", "--replay", str(FIXTURES), "--json", "--env", "devbox").stdout
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            handle.write(saved)
        done = self.run_cli("estate", "status", "--from", handle.name, "--json")
        Path(handle.name).unlink()
        report = json.loads(done.stdout)
        self.assertEqual(schema_check.validate(report, SCHEMA), [])
        age = report["saved_report_age"]
        self.assertGreater(age["age_seconds"], 0)
        self.assertIn("saved report", age["warning"])
        self.assertNotIn("saved_report_age", json.loads(saved))

    def test_two_word_resolution_is_allowlisted(self):
        done = self.run_cli("render", "project", "--help")  # scripts/render_project.py exists
        self.assertEqual(done.returncode, 2)
        self.assertIn("no such topic", done.stderr)


if __name__ == "__main__":
    unittest.main()


class FetchTagsTests(unittest.TestCase):
    def test_the_cloud_fetch_keeps_local_only_tags(self):
        class Recording(estate.Probe):
            fetched = None

            def run(self, key, argv, **kwargs):
                if key == "vuoro-cloud.fetch":
                    Recording.fetched = list(argv)
                return super().run(key, argv, **kwargs)

        estate.build_report(Recording(replay=FIXTURES), ["vuoro-cloud"], fetch=True)
        command = Recording.fetched
        self.assertIsNotNone(command)
        with tempfile.TemporaryDirectory() as tmp:
            remote, clone = Path(tmp) / "remote", Path(tmp) / "clone"
            environment = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
                           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test"}

            def git(*args):
                return subprocess.run(["git", *args], check=True, capture_output=True, text=True,
                                      env=environment).stdout

            git("init", "-q", "-b", "main", str(remote))
            git("-C", str(remote), "commit", "-qm", "1", "--allow-empty")
            git("clone", "-q", str(remote), str(clone))
            git("-C", str(clone), "tag", "local-only")
            git("-C", str(clone), "config", "fetch.prune", "true")
            git("-C", str(clone), "config", "fetch.pruneTags", "true")
            git("-C", str(remote), "tag", "v1")
            git("-C", str(clone), *command[3:-1], "origin")
            self.assertEqual(git("-C", str(clone), "tag").split(), ["local-only", "v1"])
