"""The session-scoped half of the resolved-context invariant, and what it refuses.

`docs/contracts/session-resolved-context.md` splits the invariant by lifetime and
names `AuditContext` as the *write-scoped* instance, explicitly not evidence that the
session-scoped half works. That half had a name and no producer;
`scripts/session_binding.py` is it, and these tests hold it to the three obligations
the contract states for both scopes: atomic, fail-closed on contradiction, attributed.

Two things this file is careful about, both learned on 2026-08-30.

**It is not the capsule.** Two handovers recorded `session-capsule.schema.json` as this
producer's schema. It is not: the capsule is end-of-session exhaust answering "what did
this session do", and a binding is written at the start and answers "what is this
session, and what entitled it". Producing capsules would have satisfied the plan while
leaving the entitlement question exactly as open as it was.

**Fail-closed rules get routed around when they cry wolf.** The contract lists that as
a falsifier in its own words. The first version of this producer put the entry
`source` inside `harness`, so every resume read as a contradiction — a rule that fires
on the normal case teaches its callers to disable it. The split between immutable and
per-entry fields is therefore asserted here in both directions.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/session_binding.py"
SCHEMA = ROOT / "schemas/session-binding.schema.json"
RECORDS = ROOT / "environment-record"

sys.path.insert(0, str(ROOT / "scripts"))
import schema_check  # noqa: E402
import session_binding  # noqa: E402


def _run(event: dict, bindings: Path, *, hostname: str = "workstation"):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--bindings-dir", str(bindings),
         "--records-dir", str(RECORDS), "--hostname", hostname, "--no-publish",
         "--harness", "claude"],
        input=json.dumps(event), text=True, capture_output=True,
    )


class SessionBindingV0(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bindings = self.tmp / "session-bindings"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _binding(self, session_id: str) -> dict:
        return json.loads((self.bindings / f"{session_id}.json").read_text())

    # -- attributed -------------------------------------------------------------

    def test_binding_names_environment_project_and_every_settings_layer(self):
        result = _run({"session_id": "s1", "cwd": str(ROOT), "source": "startup"},
                      self.bindings)
        self.assertEqual(result.returncode, 0, result.stderr)
        binding = self._binding("s1")

        self.assertEqual(binding["schema_version"], "session-binding/v0")
        self.assertEqual(binding["environment"]["resolution_source"], "hostname-match")
        self.assertEqual(binding["environment"]["record"]["id"], "workstation")
        self.assertEqual(binding["workspace"]["project"]["resolution_source"],
                         "ancestor-walk")
        self.assertEqual(binding["workspace"]["project"]["project_id"],
                         "981b2073-d7af-4c28-bff3-3cf807495fba")

        scopes = [s["scope"] for s in binding["entitlement"]["settings_sources"]]
        self.assertEqual(scopes, ["managed", "user", "project", "local"])
        for source in binding["entitlement"]["settings_sources"]:
            # An absent layer is part of the answer, and a present one is pinned by
            # content: that pairing is what makes "who set this" answerable later.
            self.assertEqual(source["present"], source["sha256"] is not None, source)

    def test_binding_records_the_native_instruction_walk(self):
        """TS-3: role and skills are observed, not compiled.

        The observation half of the retired `instruction_doctor.py` -- path plus
        content digest for the native root-to-CWD AGENTS.md/CLAUDE.md chain --
        lives here now. Nothing beyond the walk: no manifest, gates.json or skill
        lock comparison.
        """
        result = _run({"session_id": "s8", "cwd": str(ROOT), "source": "startup"},
                      self.bindings)
        self.assertEqual(result.returncode, 0, result.stderr)
        instructions = self._binding("s8")["instructions"]

        self.assertEqual(instructions["root_source"], "project-root")
        paths = {source["path"]: source for source in instructions["sources"]}
        self.assertIn(str(ROOT / "AGENTS.md"), paths)
        self.assertEqual(
            paths[str(ROOT / "AGENTS.md")]["sha256"],
            hashlib.sha256((ROOT / "AGENTS.md").read_bytes()).hexdigest(),
        )
        # Skills are not yet determinable at SessionStart: recorded as empty,
        # never invented.
        self.assertEqual(instructions["skills"], [])

    def test_instructions_are_recorded_per_entry_not_compared(self):
        """Instruction digests observe the entry; they must not fail a resume closed.

        Agents edit AGENTS.md/CLAUDE.md as ordinary work, and bindings written before
        the field existed carry none -- either would otherwise read as a contradiction.
        """
        workspace = self.tmp / "instructed"
        workspace.mkdir()
        (workspace / "AGENTS.md").write_text("first\n")
        _run({"session_id": "s9", "cwd": str(workspace), "source": "startup"},
             self.bindings)
        (workspace / "AGENTS.md").write_text("changed\n")
        result = _run({"session_id": "s9", "cwd": str(workspace), "source": "resume"},
                      self.bindings)
        self.assertEqual(result.returncode, 0, result.stderr)

        path = next(self.bindings.glob("*s9*.json"), None) or next(
            p for p in self.bindings.rglob("*.json") if "s9" in p.read_text())
        legacy = json.loads(path.read_text())
        legacy.pop("instructions", None)
        path.write_text(json.dumps(legacy))
        result = _run({"session_id": "s9", "cwd": str(workspace), "source": "resume"},
                      self.bindings)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_instance_satisfies_the_schema(self):
        _run({"session_id": "s2", "cwd": str(ROOT), "source": "startup"}, self.bindings)
        schema = json.loads(SCHEMA.read_text())
        self.assertEqual(schema_check.audit_schema(schema), [])
        self.assertEqual(schema_check.validate(self._binding("s2"), schema), [])

    def test_an_unresolvable_environment_says_so_rather_than_guessing(self):
        result = _run({"session_id": "s3", "cwd": str(ROOT), "source": "startup"},
                      self.bindings, hostname="NoSuchHost")
        self.assertEqual(result.returncode, 0, result.stderr)
        environment = self._binding("s3")["environment"]
        self.assertIsNone(environment["record"])
        self.assertEqual(environment["resolution_source"], "unresolved")
        # The normalizer's own answer, not a re-derivation of it: `NoSuchHost` is a
        # PascalCase hostname exactly like this host's real one.
        self.assertIn("no-such-host", environment["detail"])

    def test_a_workspace_with_no_project_toml_is_undeclared_not_invented(self):
        elsewhere = self.tmp / "unbound"
        elsewhere.mkdir()
        _run({"session_id": "s4", "cwd": str(elsewhere), "source": "startup"},
             self.bindings)
        project = self._binding("s4")["workspace"]["project"]
        self.assertIsNone(project["project_id"])
        self.assertEqual(project["resolution_source"], "undeclared")

    # -- immutable, and only where immutability is true -------------------------

    def test_a_resume_into_the_same_session_is_a_no_op(self):
        _run({"session_id": "s5", "cwd": str(ROOT), "source": "startup"}, self.bindings)
        first = self._binding("s5")
        result = _run({"session_id": "s5", "cwd": str(ROOT), "source": "resume"},
                      self.bindings)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._binding("s5"), first,
                         "a resume must not rewrite the binding it re-enters")

    def test_re_entry_from_a_different_workspace_fails_closed_and_names_the_fields(self):
        _run({"session_id": "s6", "cwd": str(ROOT), "source": "startup"}, self.bindings)
        before = self._binding("s6")
        result = _run({"session_id": "s6", "cwd": str(ROOT.parent), "source": "resume"},
                      self.bindings)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("workspace", result.stderr)
        self.assertIn("contradiction", result.stderr)
        self.assertEqual(self._binding("s6"), before,
                         "a contradiction must not overwrite the binding on record")

    def test_a_changed_settings_layer_is_a_contradiction(self):
        """The entitlement question, exercised: a shared-scope edit is visible."""
        workspace = self.tmp / "ws"
        (workspace / ".claude").mkdir(parents=True)
        settings = workspace / ".claude" / "settings.json"
        settings.write_text('{"hooks": {}}\n')
        _run({"session_id": "s7", "cwd": str(workspace), "source": "startup"},
             self.bindings)
        settings.write_text('{"hooks": {"Stop": []}}\n')
        result = _run({"session_id": "s7", "cwd": str(workspace), "source": "resume"},
                      self.bindings)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("entitlement", result.stderr)

    # -- a hook must never cost the session its start ---------------------------

    def test_unusable_input_is_reported_and_does_not_fail_the_session(self):
        for payload in ("not json", json.dumps({"cwd": str(ROOT)})):
            with self.subTest(payload=payload[:20]):
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "--bindings-dir", str(self.bindings),
                     "--records-dir", str(RECORDS), "--no-publish"],
                    input=payload, text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 0)
                self.assertTrue(result.stderr.strip(), "silence is the defect")

    # -- record_skill: skills appended after SessionStart, observed not compiled ----

    def _record_payload(self, *, session_id: str, cwd: Path, skill: str,
                        tool_name: str = "Skill") -> str:
        return json.dumps({"session_id": session_id, "cwd": str(cwd),
                           "tool_name": tool_name, "tool_input": {"skill": skill}})

    def _run_record_skill(self, payload: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--record-skill",
             "--bindings-dir", str(self.bindings)],
            input=payload, text=True, capture_output=True,
        )

    def test_record_skill_resolves_from_cwd_and_records_its_digest(self):
        workspace = self.tmp / "ws-skill"
        skill_dir = workspace / ".claude" / "skills" / "my-skill"
        skill_dir.mkdir(parents=True)
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text("---\nname: my-skill\n---\nBody.\n")
        _run({"session_id": "sk1", "cwd": str(workspace), "source": "startup"},
             self.bindings)

        binding = session_binding.record_skill(
            self.bindings, "sk1", "my-skill", cwd=workspace)

        self.assertIsNotNone(binding)
        skills = self._binding("sk1")["instructions"]["skills"]
        self.assertEqual(len(skills), 1)
        entry = skills[0]
        self.assertEqual(entry["name"], "my-skill")
        self.assertEqual(entry["path"], str(skill_file))
        self.assertEqual(entry["resolution"], "cwd")
        self.assertEqual(entry["sha256"],
                         hashlib.sha256(skill_file.read_bytes()).hexdigest())
        self.assertIsNotNone(entry["loaded_at"])

    def test_parallel_skill_events_keep_every_entry(self):
        """Separate hook processes must not replace each other's observations."""
        workspace = self.tmp / "ws-parallel"
        workspace.mkdir()
        _run({"session_id": "sk-parallel", "cwd": str(workspace),
              "source": "startup"}, self.bindings)
        names = [f"parallel-skill-{i}" for i in range(24)]
        payloads = [self._record_payload(session_id="sk-parallel", cwd=workspace,
                                         skill=name) for name in names]
        with ThreadPoolExecutor(max_workers=24) as pool:
            results = list(pool.map(self._run_record_skill, payloads))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "")
        skills = self._binding("sk-parallel")["instructions"]["skills"]
        self.assertEqual(len(skills), len(names))
        self.assertEqual({entry["name"] for entry in skills}, set(names))

    def test_record_skill_distinguishes_unresolved_and_plugin_form_names(self):
        workspace = self.tmp / "ws-unresolved"
        workspace.mkdir()
        _run({"session_id": "sk2", "cwd": str(workspace), "source": "startup"},
             self.bindings)

        session_binding.record_skill(self.bindings, "sk2", "no-such-skill",
                                     cwd=workspace)
        session_binding.record_skill(self.bindings, "sk2", "some-plugin:its-skill",
                                     cwd=workspace)

        skills = self._binding("sk2")["instructions"]["skills"]
        by_name = {entry["name"]: entry for entry in skills}
        for name in ("no-such-skill", "some-plugin:its-skill"):
            entry = by_name[name]
            self.assertIsNone(entry["path"])
            self.assertIsNone(entry["sha256"])
            self.assertEqual(entry["resolution"], "unresolved")

    def test_recorded_skill_entries_satisfy_the_schema(self):
        """The recorded shape is the contracted shape (TS-3).

        A binding holding a resolved cwd skill, an unresolved name and a
        plugin-form name -- all three shapes ``record_skill`` emits -- must
        validate against ``session-binding.schema.json``: nothing validates a
        binding at runtime today, but #2481's acceptance session will.
        """
        workspace = self.tmp / "ws-schema"
        skill_dir = workspace / ".claude" / "skills" / "my-skill"
        skill_dir.mkdir(parents=True)
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text("---\nname: my-skill\n---\nBody.\n")
        _run({"session_id": "sk5", "cwd": str(workspace), "source": "startup"},
             self.bindings)

        session_binding.record_skill(self.bindings, "sk5", "my-skill", cwd=workspace)
        session_binding.record_skill(self.bindings, "sk5", "no-such-skill",
                                     cwd=workspace)
        session_binding.record_skill(self.bindings, "sk5", "some-plugin:its-skill",
                                     cwd=workspace)

        binding = self._binding("sk5")
        self.assertEqual(len(binding["instructions"]["skills"]), 3)
        schema = json.loads(SCHEMA.read_text())
        self.assertEqual(schema_check.audit_schema(schema), [])
        self.assertEqual(schema_check.validate(binding, schema), [])

    def test_a_skill_entry_missing_loaded_at_is_rejected(self):
        workspace = self.tmp / "ws-schema-negative"
        workspace.mkdir()
        _run({"session_id": "sk6", "cwd": str(workspace), "source": "startup"},
             self.bindings)
        session_binding.record_skill(self.bindings, "sk6", "no-such-skill",
                                     cwd=workspace)
        binding = self._binding("sk6")
        del binding["instructions"]["skills"][0]["loaded_at"]

        schema = json.loads(SCHEMA.read_text())
        errors = schema_check.validate(binding, schema)
        self.assertTrue(errors, "a skill entry missing loaded_at must be rejected")

    def test_record_skill_is_idempotent_on_path_and_sha256(self):
        workspace = self.tmp / "ws-idempotent"
        skill_dir = workspace / ".claude" / "skills" / "repeatable"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("Body.\n")
        _run({"session_id": "sk3", "cwd": str(workspace), "source": "startup"},
             self.bindings)

        session_binding.record_skill(self.bindings, "sk3", "repeatable",
                                     cwd=workspace)
        session_binding.record_skill(self.bindings, "sk3", "repeatable",
                                     cwd=workspace)

        skills = self._binding("sk3")["instructions"]["skills"]
        self.assertEqual(len(skills), 1,
                         "a repeat invocation of an unchanged skill must not double")

    def test_a_non_skill_tool_payload_is_a_no_op(self):
        workspace = self.tmp / "ws-other-tool"
        workspace.mkdir()
        _run({"session_id": "sk4", "cwd": str(workspace), "source": "startup"},
             self.bindings)
        before = self._binding("sk4")

        payload = self._record_payload(session_id="sk4", cwd=workspace,
                                        skill="unused", tool_name="Bash")
        result = self._run_record_skill(payload)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._binding("sk4"), before)

    def test_a_missing_binding_returns_none_and_the_cli_still_exits_zero(self):
        self.assertIsNone(
            session_binding.record_skill(self.bindings, "no-such-session", "any",
                                         cwd=self.tmp))

        payload = self._record_payload(session_id="no-such-session", cwd=self.tmp,
                                        skill="any")
        result = self._run_record_skill(payload)
        self.assertEqual(result.returncode, 0, result.stderr)

    # -- slash loads (#2488) ------------------------------------------------------

    def _session(self, session_id="slash", *, agents=None, hook=True):
        """A bound Claude session in an isolated home, with its transcript path."""
        home = self.tmp / "home"
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        hooks = {"PostToolUse": [{"matcher": "Skill", "hooks": [
            {"type": "command", "command": "/x/hooks/session-skill.sh"}]}]}
        (home / ".claude" / "settings.json").write_text(
            json.dumps({"hooks": hooks if hook else {}}))
        workspace = self.tmp / "ws-slash"
        (workspace / ".claude" / "agents").mkdir(parents=True, exist_ok=True)
        if agents:
            (workspace / ".claude" / "agents" / "a.md").write_text(agents)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            result = _run({"session_id": session_id, "cwd": str(workspace)}, self.bindings)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.transcript = self.tmp / f"{session_id}.jsonl"
        self.transcript.write_text("")
        self.cwd = workspace
        return session_id

    def _write(self, *records):
        with self.transcript.open("a") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")

    @staticmethod
    def _command(name, uuid="c1", args="PRIVATE ARGUMENT"):
        return {"type": "user", "uuid": uuid, "message": {"content":
                f"<command-message>{name}</command-message>\n<command-name>/{name}"
                f"</command-name>\n<command-args>{args}</command-args>"}}

    @staticmethod
    def _expansion(text="# Skill body", parent="c1", **extra):
        return {"type": "user", "uuid": "e-" + parent, "parentUuid": parent, "isMeta": True,
                "timestamp": "2026-12-01T10:00:00.000Z",
                "message": {"content": [{"type": "text", "text": text}]}, **extra}

    PROMPT = {"type": "user", "uuid": "p", "message": {"content": "do the work"}}

    def _scan(self, session_id="slash"):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            session_binding.scan_skills(self.bindings, session_id, self.transcript,
                                        cwd=self.cwd)
        self.scan_error = err.getvalue()
        return self._binding(session_id)["instructions"]

    def _read(self, session_id="slash", **kwargs):
        return session_binding.read_skills(
            self._binding(session_id), self.transcript, **kwargs)

    def test_a_slash_load_is_recorded_once_with_a_digest_and_no_content(self):
        self._session()
        skill = self.cwd / ".claude" / "skills" / "my-skill" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("on disk")
        self._write(self.PROMPT, self._command("my-skill"),
                    {"type": "attachment"}, self._expansion("SECRET BODY"),
                    self._command("plug:in", "c2", args=""), self._expansion("other", "c2"))
        self._scan()
        instructions = self._scan()  # a re-scan adds nothing

        first, second = instructions["skills"]
        self.assertIsNone(first["loaded_sha256"])  # it had arguments, which a digest would betray
        self.assertEqual(second["loaded_sha256"], hashlib.sha256(b"other").hexdigest())
        self.assertEqual(first["sha256"], hashlib.sha256(b"on disk").hexdigest())
        self.assertEqual(first["transcript_ref"], "slash.jsonl:4")
        self.assertEqual((first["observed_via"], first["loaded_at"]),
                         ("native-slash", "2026-12-01T10:00:00.000Z"))
        self.assertEqual((second["name"], second["resolution"], second["sha256"]),
                         ("plug:in", "unresolved", None))
        stored = (self.bindings / "slash.json").read_text()
        for private in ("SECRET BODY", "PRIVATE ARGUMENT", "do the work"):
            self.assertNotIn(private, stored)
        self.assertEqual(self._read()["status"], "loaded")
        self.assertEqual(schema_check.validate(self._binding("slash"),
                                               json.loads(SCHEMA.read_text())), [])

    def test_a_digest_is_stored_only_for_a_load_without_arguments(self):
        self._session()
        bare = self._command("no-args-element", "c3")
        bare["message"]["content"] = "<command-name>/no-args-element</command-name>"
        loose = self._command("loose-text", "c5")
        loose["message"]["content"] = "<command-name>/loose-text</command-name> my words"
        late = self._command("arguments-line", "c6", args="")
        unknown = self._command("unknown-element", "c7", args="")
        unknown["message"]["content"] = ("<command-name>/unknown-element</command-name>"
                                         "<command-input>my words</command-input>")
        message = self._command("message-text", "c8", args="")
        message["message"]["content"] = ("<command-message>message-text my words"
                                         "</command-message><command-name>/message-text</command-name>")
        harness = self._command("harness", "c9", args="")
        harness["message"]["content"] = ("<command-message>harness</command-message>"
                                         "<command-name>harness</command-name>"
                                         "<skill-format>true</skill-format>")
        self._write(self._command("blank", "c1", args=" \n"), self._expansion("a", "c1"),
                    self._command("multi", "c2", args="one\ntwo <b>"), self._expansion("b", "c2"),
                    bare, self._expansion("c", "c3"),
                    self._command("typed", "c4", args="x <command-args></command-args>"),
                    self._expansion("d", "c4"), loose, self._expansion("e", "c5"),
                    late, self._expansion("body\n\nARGUMENTS: my words", "c6"),
                    unknown, self._expansion("f", "c7"), message, self._expansion("g", "c8"),
                    harness, self._expansion("h", "c9"))
        digests = {s["name"]: s["loaded_sha256"] for s in self._scan()["skills"]}
        self.assertEqual(digests, {"blank": hashlib.sha256(b"a").hexdigest(),
                                   "no-args-element": hashlib.sha256(b"c").hexdigest(),
                                   "multi": None, "typed": None, "loose-text": None,
                                   "arguments-line": None, "unknown-element": None,
                                   "message-text": None,
                                   "harness": hashlib.sha256(b"h").hexdigest()})
        self.assertEqual(self._read()["status"], "loaded")

    def test_a_rescan_after_the_skill_file_changed_adds_no_duplicate(self):
        self._session()
        skill = self.cwd / ".claude" / "skills" / "my-skill" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("one")
        self._write(self._command("my-skill"), self._expansion(), self._command("late", "c2"))
        self.assertEqual(len(self._scan()["skills"]), 1)  # incomplete: "late" has no result yet
        skill.write_text("two")
        self.assertEqual(len(self._scan()["skills"]), 1)

    def test_records_that_are_not_slash_loads_add_nothing(self):
        self._session()
        self._write(
            self._command("clear"),  # followed by an unrelated isMeta record, as measured
            {"type": "user", "uuid": "m", "parentUuid": "system-1", "isMeta": True,
             "message": {"content": "<local-command-caveat>x</local-command-caveat>"}},
            self._command("model", "c2"),
            {"type": "user", "parentUuid": "c2",
             "message": {"content": "<local-command-stdout>x</local-command-stdout>"}},
            {"type": "user", "uuid": "f",
             "message": {"content": "please run /recording-acceptance or "
                         "<command-name>/recording-acceptance</command-name>"}},
            self.PROMPT)
        self.assertEqual(self._scan()["skills"], [])
        self.assertEqual(self._read()["status"], "none-loaded")

    def test_an_unscanned_session_reads_as_unknown(self):
        self._session()
        self._write(self.PROMPT)
        result = self._read()
        self.assertEqual((result["skills"], result["complete"], result["status"]),
                         ([], False, "unknown"))
        self.assertEqual(result["paths"]["native-slash"], "unknown")
        self.assertEqual(session_binding.read_skills({})["status"], "unknown")

    def test_a_late_load_is_unknown_until_the_next_scan(self):
        self._session()
        self._write(self.PROMPT)
        boundary = self._scan()["skill_scan"]["offset_bytes"]
        self.assertEqual(self._read()["status"], "none-loaded")

        self._write(self._command("late"), self._expansion())
        self.assertEqual(self._read()["status"], "unknown")
        self.assertEqual(self._read(boundary=boundary)["status"], "none-loaded")
        self.assertEqual(self._read(boundary=boundary + 1)["status"], "unknown")
        # Without the transcript nothing proves where the session ended.
        self.assertEqual(session_binding.read_skills(self._binding("slash"))["status"],
                         "unknown")

        self.assertEqual([s["name"] for s in self._scan()["skills"]], ["late"])
        self.assertTrue(self._read()["complete"])

    def test_a_failed_scan_is_unknown_and_keeps_the_old_checkpoint(self):
        tails = {
            "partial line": b'{"type": "user"',
            "corrupt line": b"{nope}\n",
            "not a record": b"[]\n",
            "command still open": json.dumps(self._command("open")).encode() + b"\n",
            "unlinked expansion": (json.dumps(self._command("s")) + "\n" + json.dumps(
                self._expansion(parent="elsewhere")) + "\n").encode(),
            "expansion without a command": json.dumps(self._expansion(
                "Base directory for this skill: /x")).encode() + b"\n",
            "expansion of a local command": (json.dumps(self._command("clear")) + "\n" +
                json.dumps(self._expansion()) + "\n").encode(),
        }
        for index, (label, tail) in enumerate(tails.items()):
            with self.subTest(label):
                session = self._session(f"fail{index}")
                self._write(self.PROMPT)
                good = self._scan(session)["skill_scan"]
                with self.transcript.open("ab") as handle:
                    handle.write(tail)
                instructions = self._scan(session)
                self.assertIn("skill scan incomplete", self.scan_error)
                self.assertEqual(instructions["skill_scan"], good)
                self.assertEqual({row["path"]: row["status"] for row in
                                  instructions["skill_coverage"]}["native-slash"], "unknown")
                self.assertEqual(instructions["skills"], [])
                self.assertEqual(self._read(session)["status"], "unknown")

    @staticmethod
    def _injected(name, uuid="c1"):
        """The command record the harness writes itself: isMeta, and no slash."""
        return {"type": "user", "uuid": uuid, "isMeta": True, "message": {"content":
                f"<command-message>{name}</command-message>\n<command-name>{name}"
                "</command-name>\n<skill-format>true</skill-format>"}}

    def test_a_load_whose_command_record_is_meta_is_recorded(self):
        self._session()
        self._write(self.PROMPT, self._injected("workflow-authoring"),
                    self._expansion("Base directory for this skill: /x"))
        self.assertEqual([s["name"] for s in self._scan()["skills"]], ["workflow-authoring"])
        self.assertEqual(self._read()["status"], "loaded")
        self.assertTrue(self._read()["complete"])

    @staticmethod
    def _skill_call(name, call="t1", *, error=False, result=True, expansion=True):
        records = [{"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": call, "name": "Skill", "input": {"skill": name}}]}}]
        if result:
            records.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": call, "is_error": error,
                 "content": "x"}]}})
        if expansion:
            records.append({"type": "user", "isMeta": True, "sourceToolUseID": call,
                            "message": {"content": [{"type": "text", "text":
                                        "Base directory for this skill: /x"}]}})
        return records

    def test_a_skill_call_the_hook_did_not_record_is_unknown(self):
        cases = {"expansion": {}, "forked, no expansion": {"expansion": False},
                 "no result yet": {"result": False, "expansion": False}}
        for index, (label, kwargs) in enumerate(cases.items()):
            with self.subTest(label):
                session = self._session(f"call{index}")
                self._write(self.PROMPT, *self._skill_call("missed", **kwargs))
                self._scan(session)
                result = self._read(session)
                self.assertEqual((result["paths"]["skill-tool"], result["status"]),
                                 ("unknown", "unknown"))
                session_binding.record_skill(self.bindings, session, "missed", cwd=self.cwd)
                self.assertTrue(self._read(session)["complete"])
                self.assertEqual(len(self._binding(session)["instructions"]["skills"]), 1)

    def test_a_refused_skill_call_loaded_nothing(self):
        self._session()
        self._write(self.PROMPT, *self._skill_call("nope", error=True, expansion=False))
        self._scan()
        self.assertEqual(self._read()["status"], "none-loaded")

    def test_a_tool_expansion_without_its_call_is_unknown(self):
        self._session()
        self._write(self.PROMPT, self._skill_call("lost")[-1])
        self._scan()
        self.assertEqual(self._read()["status"], "unknown")

    def test_a_subagents_unrecorded_skill_call_is_unknown(self):
        self._session()
        self._write(self.PROMPT)
        self._scan()
        child = self.tmp / "slash" / "subagents" / "agent-1.jsonl"
        child.parent.mkdir(parents=True)
        child.write_text("".join(json.dumps(r) + "\n" for r in self._skill_call("inner")))
        self.assertEqual(self._read()["status"], "unknown")
        session_binding.record_skill(self.bindings, "slash", "inner", cwd=self.cwd)
        self.assertTrue(self._read()["complete"])

    def test_doubtful_records_leave_the_scan_incomplete(self):
        string = {"type": "user", "uuid": "s", "parentUuid": "elsewhere", "isMeta": True,
                  "message": {"content": "expanded text"}}
        stdout = {"type": "user", "parentUuid": "c1", "message": {
            "content": "<local-command-stdout>forked result</local-command-stdout>"}}
        deep = b'{"type": "user", "x": ' + b"[" * 200000 + b"]" * 200000 + b"}\n"
        cases = {
            "unlinked string expansion": [self._command("s"), string],
            "second expansion without the prefix":
                [self._command("s"), self._expansion("one"),
                 {**self._expansion("two"), "parentUuid": "e-c1"}],
            "second linked expansion":
                [self._command("s"), self._expansion("one"), self._expansion("two")],
            "string expansion without a command": [{**string, "message": {
                "content": "Base directory for this skill: /x"}}],
            "command followed by a prompt": [self._command("forked"), self.PROMPT],
            "command with only output": [self._command("forked"), stdout],
            "command then a tool load": [self._command("s"), self._skill_call("t")[-1]],
            "unfamiliar command record": [{"type": "user", "message": {
                "content": "<command-new>s</command-new>"}}],
            "no message": [{"type": "user", "isMeta": True}],
            "message is not an object": [{"type": "user", "message": "x"}],
            "very deep record": deep,
        }
        for index, (label, records) in enumerate(cases.items()):
            with self.subTest(label):
                session = self._session(f"doubt{index}")
                if isinstance(records, bytes):
                    self.transcript.write_bytes(records)
                else:
                    self._write(*records)
                self._write(self._command("after", "c9"), self._expansion("later", "c9"))
                instructions = self._scan(session)
                self.assertIn("skill scan incomplete", self.scan_error)
                self.assertNotIn("skill_scan", instructions)
                self.assertFalse(self._read(session)["complete"])
                # A doubtful record does not hide a load that is plain.
                self.assertIn("after", [s["name"] for s in instructions["skills"]])

    def test_a_scan_that_cannot_get_the_lock_gives_up_as_unknown(self):
        self._session()
        self._write(self.PROMPT)
        self._scan()
        self._write(self._command("late"), self._expansion())
        with (self.bindings / "slash.json.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(session_binding, "SCAN_LOCK_SECONDS", 0.2):
                started = time.monotonic()
                self._scan()
                self.assertLess(time.monotonic() - started, 5)
        self.assertIn("cannot scan skills", self.scan_error)
        self.assertEqual(self._read()["status"], "unknown")

    def test_an_earlier_boundary_leaves_out_later_loads(self):
        self._session()
        self._write(self.PROMPT)
        early = self.transcript.stat().st_size
        self._write(self._command("slash-later"), self._expansion())
        middle = self.transcript.stat().st_size
        self._write(*self._skill_call("tool-later"))
        session_binding.record_skill(self.bindings, "slash", "tool-later", cwd=self.cwd)
        self._scan()
        names = lambda **kw: [s["name"] for s in self._read(**kw)["skills"]]  # noqa: E731
        self.assertEqual(self._read(boundary=0)["status"], "none-loaded")
        self.assertEqual(self._read(boundary=early)["status"], "none-loaded")
        self.assertEqual(names(boundary=middle), ["slash-later"])
        self.assertEqual(sorted(names()), ["slash-later", "tool-later"])
        # A recorded load that no record places in time could be on either side.
        session_binding.record_skill(self.bindings, "slash", "unplaced", cwd=self.cwd)
        self.assertEqual(self._read(boundary=early)["status"], "unknown")

    def test_an_unreadable_or_foreign_transcript_is_unknown(self):
        self._session()
        self._write(self.PROMPT)
        self._scan()
        self.transcript.unlink()
        self._scan()
        self.assertEqual(self._read()["status"], "unknown")
        self.transcript = self.tmp / "another-session.jsonl"
        self._write(self.PROMPT)
        self.assertNotEqual(self._scan()["skill_scan"]["offset_bytes"], 0)
        self.assertEqual(self._read()["status"], "unknown")

    def test_a_replaced_transcript_is_rescanned_from_the_start(self):
        self._session()
        load = (self._command("again"), self._expansion())
        self._write(*load, self.PROMPT, self.PROMPT)
        old = self._scan()["skill_scan"]
        self.transcript.write_text("")
        self._write(*load)  # shorter: the cursor is past the end
        self.assertEqual(self._read()["status"], "loaded")
        self.assertFalse(self._read()["complete"])
        new = self._scan()
        self.assertEqual(len(new["skills"]), 1)
        self.assertLess(new["skill_scan"]["offset_bytes"], old["offset_bytes"])

        # Same path, longer, different bytes: a count alone would call this covered.
        self.transcript.write_text("")
        self._write({**self.PROMPT, "uuid": "changed"}, self._command("new", "c9"),
                    self._expansion("new body", "c9"), *[self.PROMPT] * 9)
        self.assertFalse(self._read()["complete"])
        self.assertEqual([s["name"] for s in self._scan()["skills"]], ["again", "new"])

    def test_every_other_in_use_path_must_be_observed_or_guarded(self):
        for label, kwargs, path in (
                ("no Skill hook", {"hook": False}, "skill-tool"),
                ("a preloading agent", {"agents": "---\nname: a\nskills: [x]\n---\n"},
                 "preloaded")):
            with self.subTest(label):
                session = self._session(path, **kwargs)
                self._write(self.PROMPT)
                self._scan(session)
                result = self._read(session)
                self.assertEqual(result["paths"][path], "unobserved")
                self.assertEqual(result["status"], "unknown")
        codex = session_binding.build({"session_id": "x", "cwd": str(self.tmp)},
                                      records_dir=RECORDS, harness="codex")
        self.assertEqual(session_binding.read_skills(codex)["paths"], {"codex": "unobserved"})

    def test_a_binding_from_before_coverage_stays_valid_and_unknown(self):
        self._session()
        path = self.bindings / "slash.json"
        binding = json.loads(path.read_text())
        del binding["instructions"]["skill_coverage"]
        path.write_text(json.dumps(binding))
        schema = json.loads(SCHEMA.read_text())
        self.assertEqual(schema_check.validate(binding, schema), [])
        self._write(self.PROMPT)
        self._scan()
        self.assertEqual(self._read()["paths"], {
            "skill-tool": "unknown", "native-slash": "observed", "preloaded": "unknown"})
        self.assertEqual(schema_check.validate(self._binding("slash"), schema), [])

    def test_the_scan_and_read_commands(self):
        self._session()
        self._write(self._command("cli"), self._expansion())
        command = [sys.executable, str(SCRIPT), "--bindings-dir", str(self.bindings)]
        event = {"session_id": "slash", "transcript_path": str(self.transcript),
                 "cwd": str(self.cwd)}
        for payload in (event, {}, [], {**event, "session_id": "no-binding"},
                        {**event, "session_id": "../slash"}):
            result = subprocess.run([*command, "--scan-skills"], input=json.dumps(payload),
                                    text=True, capture_output=True)
            self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([p.name for p in self.bindings.glob("no-binding*")], [])
        result = subprocess.run([*command, "--read-skills", "slash", "--transcript",
                                 str(self.transcript)], text=True, capture_output=True)
        answer = json.loads(result.stdout)
        self.assertEqual((answer["complete"], [s["name"] for s in answer["skills"]]),
                         (True, ["cli"]))


if __name__ == "__main__":
    unittest.main()
