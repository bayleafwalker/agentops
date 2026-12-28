#!/usr/bin/env python3
"""Read-only estate status report: `agentops estate status [--env X] [--json]`.

For every environment of the estate (the vuoro-shared appservice deployment, the
vuoro-cloud Hetzner PoC, and the agent hosts) this answers five questions with
facts, never with assumptions:

* desired  -- what Git (and the release tags Flux selects) declares;
* running  -- what the cluster or host is actually running;
* usable   -- what a live handshake/catalog/doctor says a client can use;
* held     -- what is deliberately or accidentally paused;
* gate     -- the next blocking gate and which recovery class applies now
              (``cancel`` / ``image-revert`` / ``forward-fix-or-restore``),
              derived from the facts above.

Every fact is ``{status, value, source, observed_at, evidence}``; a fact that could
not be observed is ``status: unknown`` with a ``reason`` and is a valid answer, not
an error. ``source`` is one of ``artifact`` (a file in Git or a recorded receipt),
``live-api`` (an HTTP/Git-remote call), ``cluster`` (kubectl get), ``document``
(a runbook statement) or ``derived`` (computed from named facts).

The report is strictly read-only: cluster probes use only kubectl reads, and the
Cloud desired workloads use a local kubectl kustomize build, isolated from the
cluster. HTTP uses GET and the host probes run diagnostics. No secret is decrypted:
vuoro-cloud's configured default pin is read from a digest-only rollout/status field;
the actual controller-consumed pin remains unknown without a distinct owner observation.
``--fetch`` updates remote-tracking refs in the local clones (no working-tree change)
so desired state is read at the deploying ref rather than at a stale local one.

Freshness: content read from a local ref is stamped with the ls-remote time when
the local sha equals the remote's, and otherwise with the ref's last fetch time
(reflog, or FETCH_HEAD when it records that ref at that sha). A local ref behind its
remote makes the desired-current gate check unknown. A moved tag makes the tag's
facts unknown.

Rules that keep derivations honest:

* the gate is ``none`` only when every hold is known and absent;
* a recovery class needs every input it depends on to be known;
* the Flux semver constraint is read from the remote Flux actually watches;
* the tag it selects is labelled a prediction, distinct from Flux's applied
  revision.

Every probe goes through one ``Probe`` object, so a live run can be recorded with
``--record DIR`` (secrets redacted before anything is written) and replayed with
``--replay DIR``; the tests use recorded fixtures and never touch the network.

The JSON shape is ``environment-record/estate-status-v1.schema.json``; ``--markdown``
(the default human output) renders the same document, and ``--from FILE`` renders
a previously saved JSON report.
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import http.client
import errno
import stat
import json
import math
import os
import re
import signal
import subprocess
import tarfile
import tempfile
import threading
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

try:  # PyYAML is a scripts/ dependency already (render_disposition_fragment).
    import yaml
except ImportError:  # pragma: no cover - exercised only on a bare interpreter
    yaml = None

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "environment-record/estate-status-v1.schema.json"
SCHEMA_VERSION = "estate-status/v1"
DEV_ROOT = Path(os.environ.get("AGENTOPS_DEV_ROOT", "/projects/dev"))

SOURCES = ("artifact", "live-api", "cluster", "document", "derived")
RECOVERY_CLASSES = ("cancel", "image-revert", "forward-fix-or-restore")
CLIENT_PROTOCOL = 1  # vuoro_client.client.PROTOCOL_VERSION
PROTOCOL_HEADER = "X-Vuoro-Client-Protocol"  # without it the service answers 426
USER_AGENT = "agentops-estate-status/1 (read-only)"
VUORO_CLOUD_USER_AGENT = "agentops-operator"

ENVIRONMENTS = ("vuoro-shared", "vuoro-cloud", "workstation", "devbox", "infra")

VUORO_SHARED = {
    "repo": DEV_ROOT / "appservice",
    "remote_url": "https://github.com/bayleafwalker/appservice.git",
    "kubeconfig": DEV_ROOT / "appservice/clusters/.kube/config",
    "namespace": "vuoro-shared",
    "app_dirs": (
        "clusters/main/kubernetes/apps/vuoro-shared",
        "clusters/main/kubernetes/apps/vuoro-shared-db",
    ),
    "deployment": "vuoro-shared",
    "endpoint": "https://vuoro-shared.apps.kotona.app",
    "service_repo": DEV_ROOT / "vuoro",
    "service_remote_url": "https://github.com/bayleafwalker/vuoro.git",
    "service_tag_prefix": "vuoro-service-v",
}

VUORO_CLOUD = {
    "repo": DEV_ROOT / "vuoro-cloud",
    "flux_source_file": "clusters/bootstrap/poc/resources.yaml",
    "kubeconfig": Path.home() / ".config/vuoro/kube/poc.yaml",
    "tunnel_interface": "vuoro-cloud-wg",
    "namespace": "vuoro-system",
    "apps_dir": "apps",
    "kustomizations": ("vuoro-cloud-operators", "vuoro-cloud-platform", "vuoro-cloud-apps"),
    "api": "https://api.vuoro.cloud",
    "profile": ROOT / "environment-record/profiles/workstation-vuoro-cloud.json",
    "operator_token_file": Path.home() / ".config/vuoro/credentials/vuoro-cloud.token",
}

HOSTS = {
    "workstation": {
        "environment_record": "environment-record/workstation-linux.vuoro-shared.json",
        "profile": "environment-record/profiles/workstation-vuoro-shared.json",
        "ssh": None,
        "envrc": DEV_ROOT / "agentops/.envrc",
        "doctor_cwd": DEV_ROOT / "agentops",
        "agentops_checkout": DEV_ROOT / "agentops",
        "maintenance_units": ("restic-backups-truenas.service", "claude-sessions-archive.service",
                              "projects-snapshot-daily.service", "projects-snapshot-weekly.service",
                              "btrbk-main.service"),
    },
    "devbox": {
        "environment_record": "environment-record/devbox-vm.vuoro-shared.json",
        "profile": "environment-record/profiles/devbox-agent-vuoro-shared.json",
        "ssh": "devbox-agent",
        "installed_profile": "~/.config/vuoro/profiles/devbox-agent-vuoro-shared.json",
        "repo_id": "agentops",
        "inbox_policy": "/etc/agentops/host-adapter/policy.json",
        "agentops_checkout": "/projects/dev/agentops",
    },
    "infra": {
        "ssh": "infra",
        "operations_only": True,
        "maintenance_units": ("talos-etcd-backup.service",),
    },
}

# ---------------------------------------------------------------- redaction

_REDACTIONS = (
    (re.compile(r"(?i)(authorization:\s*bearer\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"\bvuo_[A-Za-z0-9_]{6,}"), "vuo_[REDACTED]"),
    (re.compile(r"(?i)\b(postgres(?:ql)?|mysql|redis)://[^\s\"']+"), r"\1://[REDACTED]"),
    # key=value only where it is a credential by construction, so code such as
    # `const token=readToken()` survives: URL query parameters, upper-case env-style
    # assignments (FOO_TOKEN=..., export DB_PASSWORD=...), and libpq conninfo strings.
    (re.compile(r"(?i)([?&](?:password|passwd|secret|token|access_token|api_key|apikey)=)[^&\s\"'#]+"),
     r"\1[REDACTED]"),
    (re.compile(r"(?<![\w.])((?:export\s+)?[A-Z][A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY)[A-Z0-9_]*=)"
                r"(?!\[REDACTED\])[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:\bhost|\bdbname|\buser)=\S+\s+(?:\w+=\S+\s+)*)password=\S+"),
     r"\1password=[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "gh_[REDACTED]"),
    (re.compile(r"AGE-SECRET-KEY-[A-Z0-9]+"), "AGE-SECRET-KEY-[REDACTED]"),
)


_SECRET_KEY = re.compile(
    r"(?i)(?:password|passwd|secret|token|api[_-]?key|apikey|private[_-]?key|access[_-]?key|"
    r"credentials?|authorization|dsn|connection[_-]?string|conninfo)")
# Keys that name or point at a secret rather than hold one.
_SECRET_KEY_EXEMPT = re.compile(r"(?i)(?:_?ref|_?name|_?path|_?file|_?id|_?kind|_?type|_?hint)$")
_JSON_STRING_PAIR = re.compile(r'"((?:[^"\\]|\\.){1,80})"(\s*:\s*)"((?:[^"\\]|\\.)*)"')


def _redact_json_pair(match: re.Match) -> str:
    key, sep, value = match.group(1), match.group(2), match.group(3)
    if (not value or value == "[REDACTED]" or not _SECRET_KEY.search(key)
            or _SECRET_KEY_EXEMPT.search(key)):
        return match.group(0)
    return f'"{key}"{sep}"[REDACTED]"'


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    # JSON (and JSON-in-text) string values under credential-like keys: "password": "x".
    return _JSON_STRING_PAIR.sub(_redact_json_pair, text)


def _redact_token_fragments(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        for secret in secrets:
            token = secret[7:] if secret.lower().startswith("bearer ") else secret
            if len(token) < 8:
                continue
            spans = []
            for i in range(len(token) - 7):
                gram = token[i:i + 8]
                start = 0
                while (at := value.find(gram, start)) >= 0:
                    spans.append((at, at + 8)); start = at + 1
            if spans:
                spans.sort(); merged = []
                for a, b in spans:
                    if merged and a <= merged[-1][1]: merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
                    else: merged.append((a, b))
                for a, b in reversed(merged): value = value[:a] + "[REDACTED]" + value[b:]
        return redact(value)
    if isinstance(value, dict):
        return {_redact_token_fragments(k, secrets): _redact_token_fragments(v, secrets) for k, v in value.items()}
    if isinstance(value, list): return [_redact_token_fragments(v, secrets) for v in value]
    if isinstance(value, tuple): return tuple(_redact_token_fragments(v, secrets) for v in value)
    return value


# ---------------------------------------------------------------- emit guard
#
# A second, independent line of defence: before any report leaves the process (stdout or
# MCP), every string in it is scanned with detectors that share nothing with redact(),
# and a string that trips one is replaced as a whole (fail closed).

_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_USERINFO = re.compile(r"\b[A-Za-z0-9_.-]+:[^@\s/:\"']{3,}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_PREFIXED = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9]{20,}|"
                       r"AKIA[0-9A-Z]{16}|vuo_[a-z]+_[A-Za-z0-9]{8,})")
_CANDIDATE = re.compile(r"[A-Za-z0-9+/_=-]{24,}")
GUARD_PLACEHOLDER = "[REDACTED: possible secret]"


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(c / len(text) * math.log2(c / len(text)) for c in counts.values())


def secret_findings(text: str) -> list[str]:
    """Kinds of secret-looking content in ``text`` (empty when clean)."""
    found = [kind for kind, pattern in (("jwt", _JWT), ("userinfo", _USERINFO), ("pem", _PEM),
                                        ("prefixed-token", _PREFIXED)) if pattern.search(text)]
    for match in _CANDIDATE.finditer(text):
        token = match.group(0)
        if re.fullmatch(r"[0-9a-f]+", token) or re.fullmatch(r"[a-z0-9-]+", token):
            continue  # hex shas/digests and lower-case slugs (names, uids)
        if re.fullmatch(r"[A-Za-z0-9_-]+", token) and "_" in token and not re.search(r"\d{3}", token):
            continue  # identifiers such as SPRINTCTL_VUORO_PROFILE
        if (re.search(r"[A-Z]", token) and re.search(r"[a-z]", token) and re.search(r"\d", token)
                and _entropy(token) > 4.2):
            found.append("high-entropy")
            break
    return found


_PLAIN_KEY = re.compile(r"[\w-]+")


def _key_segment(key: str) -> str:
    """Path segment for a dict key: ``.key``, or ``["key"]`` (JSON escaping) if not word chars/-."""
    return f".{key}" if _PLAIN_KEY.fullmatch(key) else f"[{json.dumps(key)}]"


def guard(value: Any, path: str = "$", hits: list[str] | None = None) -> tuple[Any, list[str]]:
    """Copy of ``value`` with every secret-looking string or key replaced whole; returns the paths.

    A secret-looking key becomes ``GUARD_PLACEHOLDER#n`` (n skips existing sibling keys) and
    its value is replaced by the placeholder."""
    hits = [] if hits is None else hits
    if isinstance(value, str):
        if secret_findings(value):
            hits.append(path)
            return GUARD_PLACEHOLDER, hits
        return value, hits
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        taken = set(value)
        n = 0
        for k, v in value.items():
            if secret_findings(k):
                n += 1
                while f"{GUARD_PLACEHOLDER}#{n}" in taken:
                    n += 1
                key = f"{GUARD_PLACEHOLDER}#{n}"
                taken.add(key)
                hits.append(path + _key_segment(key))
                out[key] = GUARD_PLACEHOLDER
            else:
                out[k] = guard(v, path + _key_segment(k), hits)[0]
        return out, hits
    if isinstance(value, list):
        return [guard(v, f"{path}[{i}]", hits)[0] for i, v in enumerate(value)], hits
    return value, hits


_QUOTED = r'\["(?:[^"\\]|\\.)*"\]'
_SEGMENT = rf"\.([\w-]+)|\[(\d+)\]|({_QUOTED})"
GUARD_PATH = re.compile(rf"\$(?:\.[\w-]+|\[\d+\]|{_QUOTED})*")


def _segments(path: str) -> list[str | int] | None:
    """Parse a guard path into keys / indexes; None if a quoted segment is not a JSON string."""
    out: list[str | int] = []
    for key, index, quoted in re.findall(_SEGMENT, path):
        if quoted:
            try:
                key = json.loads(quoted[1:-1])
            except ValueError:
                return None
            out.append(key)
        elif index:
            out.append(int(index))
        else:
            out.append(key)
    return out


def is_guard_path(value: Any) -> bool:
    return (isinstance(value, str) and GUARD_PATH.fullmatch(value) is not None
            and not secret_findings(value) and _segments(value) is not None)


def resolves_to_placeholder(report: Any, path: str) -> bool:
    """True if walking ``path`` (``.key`` / ``["key"]`` / ``[n]`` segments) through ``report``
    lands on the guard placeholder: the only proof that an earlier redaction record is genuine."""
    segments = _segments(path)
    if segments is None:
        return False
    node = report
    for seg in segments:
        if isinstance(seg, int):
            if not isinstance(node, list) or seg >= len(node):
                return False
            node = node[seg]
        else:
            if not isinstance(node, dict) or seg not in node:
                return False
            node = node[seg]
    return node == GUARD_PLACEHOLDER


def remap_guard_paths(paths: Any, kept_indexes: list[int]) -> list[str]:
    """After filtering ``environments`` (``--from --env``), point recorded paths at the
    environments' new positions and drop paths of environments that were filtered out."""
    if not isinstance(paths, list):
        return []
    new_index = {old: new for new, old in enumerate(kept_indexes)}
    out = []
    for path in paths:
        if not is_guard_path(path):
            continue
        match = re.match(r'\$(?:\.environments|\["environments"\])\[(\d+)\]', path)
        if match is None:
            out.append(path)
        elif int(match.group(1)) in new_index:
            out.append(f"$.environments[{new_index[int(match.group(1))]}]" + path[match.end():])
    return out


def guard_report(report: dict[str, Any]) -> dict[str, Any]:
    """The report as it may be emitted: guarded, with the redacted paths listed.

    Paths redacted by an earlier emission (a saved report re-emitted with --from) are
    kept: the placeholder no longer trips the detector, but the record of it must survive.
    The earlier list is untrusted input too: an entry is kept only if it is path-shaped,
    clean, and resolves in this report to the placeholder; anything else is dropped."""
    earlier = report.get("guard_redactions")
    earlier = [p for p in earlier if is_guard_path(p) and resolves_to_placeholder(report, p)] \
        if isinstance(earlier, list) else []
    clean, hits = guard({k: v for k, v in report.items() if k != "guard_redactions"})
    merged = list(dict.fromkeys(earlier + hits))
    if merged:
        clean["guard_redactions"] = merged
    return clean


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------- probes


def _apply(transform: Callable[[str], str] | None, text: str) -> str:
    """Minimize raw output before it is kept (smaller fixtures, nothing unread retained)."""
    if transform is None:
        return text
    try:
        return transform(text)
    except Exception:  # noqa: BLE001 - unparseable output is kept verbatim and fails at parse
        return text


def _minimize_k8s(text: str) -> str:
    """Drop managedFields, annotations and pod/container env from kubectl JSON."""
    doc = json.loads(text)

    def strip(item: dict[str, Any]) -> None:
        meta = item.get("metadata") or {}
        meta.pop("managedFields", None)
        meta.pop("annotations", None)
        spec = item.get("spec") or {}
        for holder in (spec, (spec.get("template") or {}).get("spec") or {},
                       (((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("spec") or {}):
            for container in holder.get("containers", []) + holder.get("initContainers", []):
                for noisy in ("env", "envFrom", "command", "args", "volumeMounts"):
                    container.pop(noisy, None)
            holder.pop("volumes", None)
        status = item.get("status") or {}
        status.pop("inventory", None)

    for item in doc.get("items", [doc]):
        strip(item)
    return json.dumps(doc, sort_keys=True)


def _minimize_catalog(text: str) -> str:
    doc = json.loads(text)
    doc["operations"] = [{"name": o.get("name"), "owning_domain": o.get("owning_domain")}
                         for o in doc.get("operations", [])]
    return json.dumps(doc, sort_keys=True)


REPORT_LIMIT_SECONDS = 90  # below the 120 s every MCP client and estate_mcp.live_report allow


def _run_child(argv: list[str], *, timeout: float, stdin: str | None = None,
               children: set[subprocess.Popen] | None = None,
               **kwargs: Any) -> subprocess.CompletedProcess:
    """``subprocess.run`` for text output that on a timeout kills the child's whole process
    group, so an ssh or credential helper it started does not outlive the report. ``children``
    holds the running child, for a caller that must stop it from another thread."""
    child = subprocess.Popen(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                             start_new_session=True, **kwargs)
    if children is not None:
        children.add(child)
    try:
        stdout, stderr = child.communicate(stdin, timeout=timeout)
    except BaseException:
        _kill_group(child)
        try:
            child.communicate(timeout=2)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass  # a process that left the group still holds a pipe; do not wait for it
        raise
    finally:
        if children is not None:
            children.discard(child)
    return subprocess.CompletedProcess(argv, child.returncode, stdout, stderr)


def _kill_group(child: subprocess.Popen) -> None:
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _within(seconds: float, call: Callable[[], Any]) -> Any:
    """``call()`` under a wall-clock limit. A socket timeout restarts with every read and every
    address tried, so a trickling server can hold one request far longer than it says. The
    abandoned thread is a daemon and cannot delay exit."""
    outcome: dict[str, Any] = {}

    def work() -> None:
        try:
            outcome["value"] = call()
        except BaseException as error:  # noqa: BLE001 - raised again in the caller
            outcome["error"] = error

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise TimeoutError
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


class Probe:
    """Single choke point for every observation: live, recording, or replay.

    ``limit_seconds`` bounds the whole report. A slow source uses up its own probes; once the
    limit is reached the remaining probes report ``unknown`` instead of the report failing."""

    def __init__(self, *, record: Path | None = None, replay: Path | None = None,
                 limit_seconds: float | None = None) -> None:
        self.limit_seconds = limit_seconds
        self._deadline = None if limit_seconds is None else time.monotonic() + limit_seconds
        self._children: set[subprocess.Popen] = set()
        self.record = record
        self.replay = replay
        self._secrets: list[str] = []
        if record:
            record.mkdir(parents=True, exist_ok=True)

    @property
    def mode(self) -> str:
        return "replay" if self.replay else "live"

    def _allowed(self, timeout: float) -> float:
        """The probe's own timeout, cut to what is left of the report's limit; 0 when none is."""
        if self._deadline is None:
            return timeout
        return max(0.0, min(timeout, self._deadline - time.monotonic()))

    def stop(self) -> None:
        """End running probes and start no more (Ctrl-C: children are in their own sessions)."""
        self._deadline = 0.0
        for child in list(self._children):
            _kill_group(child)

    def _timeout_reason(self, timeout: float, allowed: float) -> str:
        if self.limit_seconds is None:
            return f"timed out after {timeout}s"
        if allowed <= 0:
            return f"not probed: the report reached its {self.limit_seconds:g}s limit"
        if allowed < timeout:
            return f"timed out after {allowed:.0f}s: the report reached its {self.limit_seconds:g}s limit"
        return f"timed out after {timeout}s"

    def observation_date(self):
        if self.replay:
            stamps = []
            for path in self.replay.glob("*.json"):
                try:
                    stamp = json.loads(path.read_text(encoding="utf-8")).get("observed_at")
                    if stamp: stamps.append(datetime.fromisoformat(stamp.replace("Z", "+00:00")))
                except (OSError, ValueError, AttributeError):
                    continue
            if stamps: return max(stamps).date()
        return datetime.now(UTC).date()

    def _fixture(self, key: str) -> Path:
        return (self.replay or self.record) / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', key)}.json"

    def _replayed(self, key: str) -> dict[str, Any]:
        path = self._fixture(key)
        if not path.exists():
            return {"ok": False, "error": f"no recorded fixture for probe {key!r}",
                    "observed_at": None, "evidence": key}
        return json.loads(path.read_text(encoding="utf-8"))

    def register_secret(self, value: str | None) -> None:
        if value and value not in self._secrets:
            self._secrets.append(value)

    def _store(self, key: str, result: dict[str, Any]) -> dict[str, Any]:
        result = _redact_token_fragments(result, self._secrets)
        if self.record:
            self._fixture(key).write_text(json.dumps(result, indent=1, sort_keys=True) + "\n",
                                          encoding="utf-8")
        return result

    def run(self, key: str, argv: list[str], *, evidence: str | None = None,
            cwd: Path | None = None, env: dict[str, str] | None = None,
            unset: tuple[str, ...] = (), stdin: str | None = None,
            timeout: int = 30, transform: Callable[[str], str] | None = None) -> dict[str, Any]:
        if argv and argv[0] == "kubectl" and not set(argv[1:2]) <= {"get", "version"}:
            raise ValueError(f"estate status is read-only; refusing kubectl {argv[1:2]}")
        if self.replay:
            return self._replayed(key)
        full_env = {**os.environ, **(env or {})}
        for name in unset:
            full_env.pop(name, None)
        observed = _now()
        allowed = self._allowed(timeout)
        try:
            if allowed <= 0:
                raise subprocess.TimeoutExpired(argv, 0)
            # Never inherit our stdin: under `agentops estate mcp` it is the JSON-RPC
            # channel, and a child (ssh, kubectl) reading it would eat protocol messages.
            done = _run_child(argv, cwd=cwd, env=full_env, timeout=allowed, stdin=stdin,
                              children=self._children)
            stdout = _apply(transform, done.stdout) if done.returncode == 0 else done.stdout
            result = {"ok": done.returncode == 0, "rc": done.returncode,
                      "stdout": redact(stdout), "stderr": redact(done.stderr[-2000:])}
        except subprocess.TimeoutExpired:
            result = {"ok": False, "rc": None, "stdout": "", "stderr": "",
                      "error": self._timeout_reason(timeout, allowed)}
        except OSError as error:
            result = {"ok": False, "rc": None, "stdout": "", "stderr": "",
                      "error": f"cannot execute {argv[0]}: {error.strerror or error}"}
        result.update(observed_at=observed, evidence=evidence or " ".join(argv))
        if not result["ok"] and "error" not in result:
            tail = result["stderr"].strip().splitlines()[-1:] or [f"exit {result['rc']}"]
            result["error"] = tail[0][:300]
        return self._store(key, result)

    def cloud_controller_pin_receipt(self, key: str, kubeconfig: Path, namespace: str,
                                     pod: str) -> dict[str, Any]:
        """Read only the current controller's log; never retain unrelated log text."""
        if not is_dns1123(namespace) or not is_dns1123(pod):
            return {"ok": False, "error": "invalid controller pod identity"}
        if self.replay:
            return self._replayed(key)
        path = f"/api/v1/namespaces/{namespace}/pods/{pod}/log?container=controller"
        argv = ["kubectl", "get", "--raw", path, "--request-timeout=15s"]
        result = {"observed_at": _now(), "evidence": f"KUBECONFIG={kubeconfig} {' '.join(argv)}"}
        try:
            allowed = self._allowed(25)
            if allowed <= 0:
                raise subprocess.TimeoutExpired(argv, 0)
            done = _run_child(argv, env={**os.environ, "KUBECONFIG": str(kubeconfig)}, timeout=allowed,
                              children=self._children)
            if done.returncode != 0:
                raise ValueError("controller log read failed")
            result.update(ok=True, stdout=json.dumps(_controller_pin_receipt(done.stdout)))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            result.update(ok=False, error="controller startup pin receipt missing, malformed, or unavailable")
        return self._store(key, result)

    def cloud_app_workloads(self, key: str, repo: Path, commit: str) -> dict[str, Any]:
        """Build the pinned Flux application tree; retain only workload metadata."""
        if self.replay:
            return self._replayed(key)
        observed = _now()
        evidence = f"git:{repo.name}@{commit} Flux vuoro-cloud-apps | local kubectl kustomize"
        result: dict[str, Any] = {"observed_at": observed, "evidence": evidence}
        try:
            workloads = _compose_cloud_workloads(repo, commit, allowed=self._allowed)
        except CompositionUnavailable as error:
            result.update(ok=False, error=str(error))
        except (OSError, ValueError, subprocess.TimeoutExpired, tarfile.TarError):
            # Renderer/archiver errors can include manifest or Secret content.
            result.update(ok=False, error="could not build the local Flux application tree")
        else:
            result.update(ok=True, stdout=redact(json.dumps(workloads, sort_keys=True)))
        return self._store(key, result)

    def http(self, key: str, url: str, *, headers: dict[str, str] | None = None,
             secret_headers: dict[str, str] | None = None, timeout: int = 15,
             transform: Callable[[str], str] | None = None) -> dict[str, Any]:
        """GET only. ``secret_headers`` are sent but never recorded or echoed."""
        if self.replay:
            return self._replayed(key)
        # Cloudflare (api.vuoro.cloud) challenges urllib's default User-Agent with a 403.
        request = urllib.request.Request(url, method="GET", headers={"User-Agent": USER_AGENT, **(headers or {})})
        for name, value in (secret_headers or {}).items():
            request.add_unredirected_header(name, value)
            self._secrets.append(value)
        observed = _now()
        shown = " ".join(f"-H '{k}: {v}'" for k, v in (headers or {}).items())
        if secret_headers:
            shown += " " + " ".join(f"-H '{k}: [REDACTED]'" for k in secret_headers)
        evidence = f"GET {url} {shown}".strip()
        allowed = self._allowed(timeout)
        if allowed <= 0:
            return self._store(key, {"ok": False, "status": None, "body": "",
                                     "error": self._timeout_reason(timeout, allowed),
                                     "observed_at": observed, "evidence": evidence})
        try:
            class NoSecretRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, response_headers, newurl):
                    if secret_headers:
                        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", response_headers, fp)
                    return super().redirect_request(req, fp, code, msg, response_headers, newurl)
            opener = urllib.request.build_opener(NoSecretRedirect())

            def exchange() -> tuple[int, bytes, dict[str, str]]:
                try:
                    with opener.open(request, timeout=allowed) as response:
                        return response.status, response.read(400_001), dict(response.headers)
                except urllib.error.HTTPError as error:
                    if error.code in (301, 302, 303, 307, 308) and secret_headers:
                        raise
                    return error.code, error.read(400_001), dict(error.headers or {})

            status, body, hdrs = _within(allowed, exchange)
        except TimeoutError:
            return self._store(key, {"ok": False, "status": None, "body": "",
                                     "error": f"unreachable: {self._timeout_reason(timeout, allowed)}",
                                     "observed_at": observed, "evidence": evidence})
        except urllib.error.HTTPError as error:  # only a refused redirect gets here
            error.close()
            return self._store(key, {"ok": False, "status": None, "body": "", "error": "redirect refused",
                                     "observed_at": observed, "evidence": evidence})
        except (ValueError, UnicodeError):
            return self._store(key, {"ok": False, "status": None, "body": "",
                                     "error": "request header rejected", "observed_at": observed, "evidence": evidence})
        except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as error:
            return self._store(key, {"ok": False, "status": None, "body": "",
                                     "error": f"unreachable: {getattr(error, 'reason', None) if isinstance(getattr(error, 'reason', None), str) else 'request failed'}",
                                     "observed_at": observed, "evidence": evidence})
        keep = {k.lower(): v for k, v in hdrs.items() if k.lower() in {"etag", "content-type"}}
        decoded = body.decode("utf-8", "replace")
        secrets = list((secret_headers or {}).values())
        secrets += [v[7:] for v in secrets if v.lower().startswith("bearer ")]
        for secret in secrets:
            for n in range(len(secret), 7, -1):
                decoded = decoded.replace(secret[:n], "[REDACTED]")
        result = {"ok": 200 <= status < 300, "status": status,
                  "body": redact(_apply(transform if 200 <= status < 300 else None,
                                        decoded)[:400_000]),
                  "headers": keep, "observed_at": observed, "evidence": evidence}
        if not result["ok"]:
            content_type = str(keep.get("content-type", "")).lower()
            detail = "" if "html" in content_type or status in (401, 403) else redact(decoded[:120])
            result["error"] = redact(f"HTTP {status}: {detail}")
        return self._store(key, result)


# ---------------------------------------------------------------- facts


def known(value: Any, source: str, evidence: str, observed_at: str | None) -> dict[str, Any]:
    assert source in SOURCES, source
    return {"status": "known", "value": value, "source": source,
            "observed_at": observed_at, "evidence": evidence}


def unknown(reason: str, source: str, evidence: str,
            observed_at: str | None = None) -> dict[str, Any]:
    assert source in SOURCES, source
    return {"status": "unknown", "value": None, "source": source,
            "observed_at": observed_at, "evidence": evidence, "reason": reason}


def is_known(fact: dict[str, Any] | None) -> bool:
    return bool(fact) and fact["status"] == "known"


def from_probe(result: dict[str, Any], source: str,
               parse: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    """Known(parse(result)) when the probe succeeded and parsing did; else unknown."""
    if not result.get("ok"):
        return unknown(result.get("error") or "probe failed", source, result.get("evidence", "?"),
                       result.get("observed_at"))
    try:
        value = parse(result)
    except Exception as error:  # noqa: BLE001 - any parse failure is an unknown, by design
        return unknown(f"unparseable probe output: {type(error).__name__}: {error}"[:300],
                       source, result["evidence"], result.get("observed_at"))
    return known(value, source, result["evidence"], result.get("observed_at"))


def _json_out(result: dict[str, Any]) -> Any:
    return json.loads(result["stdout"] if "stdout" in result else result["body"])


DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def digest_of(ref: str | None) -> str | None:
    match = DIGEST.search(ref or "")
    return match.group(0) if match else None


# ---------------------------------------------------------------- git helpers


def git(probe: Probe, key: str, repo: Path, *args: str, timeout: int = 30,
        transform: Callable[[str], str] | None = None) -> dict[str, Any]:
    return probe.run(key, ["git", "-C", str(repo), *args], timeout=timeout, transform=transform,
                     evidence=f"git -C {repo} {' '.join(args)}")


def ls_remote_head(probe: Probe, key: str, url: str, branch: str = "main") -> dict[str, Any]:
    result = probe.run(key, ["git", "ls-remote", url, f"refs/heads/{branch}"], timeout=30)
    return from_probe(result, "live-api", lambda r: r["stdout"].split()[0])


def ls_remote_tags(probe: Probe, key: str, url: str) -> dict[str, Any]:
    result = probe.run(key, ["git", "ls-remote", "--tags", url], timeout=30)

    def parse(r: dict[str, Any]) -> dict[str, str]:
        tags: dict[str, str] = {}
        for line in r["stdout"].splitlines():
            sha, _, ref = line.partition("\t")
            if not ref.startswith("refs/tags/"):
                continue
            name = ref[len("refs/tags/"):]
            if name.endswith("^{}"):
                tags[name[:-3]] = sha  # peeled commit wins over the tag object
            else:
                tags.setdefault(name, sha)
        return tags

    return from_probe(result, "live-api", parse)


_FETCH_TIME = (
    'gitdir=$(git -C "$1" rev-parse --absolute-git-dir) || exit 1\n'
    'printf "reflog=%s\\n" "$(git -C "$1" reflog -n1 --date=iso-strict --format=%gd "$2" 2>/dev/null)"\n'
    # FETCH_HEAD counts only if it records this very branch, from this remote, at the sha the
    # ref has now: then its mtime is when that state was last confirmed by a fetch.
    'remote=${2%%/*}; branch=${2#*/}\n'
    'url=$(git -C "$1" remote get-url "$remote" 2>/dev/null); url=${url%.git}\n'
    'want="branch '"'"'$branch'"'"' of $url"\n'
    'fsha=$(awk -F "\\t" -v w="$want" \'$3 == w {print $1; exit}\' "$gitdir/FETCH_HEAD" 2>/dev/null)\n'
    'if [ -n "$url" ] && [ -n "$fsha" ] && [ "$fsha" = "$(git -C "$1" rev-parse "$2" 2>/dev/null)" ]; then\n'
    '  printf "fetch_head_mtime=%s\\n" "$(stat -c %Y "$gitdir/FETCH_HEAD")"\n'
    'fi\n'
)


def ref_fetch_time(probe: Probe, key: str, repo: Path, ref: str) -> str | None:
    """When the local ``ref`` was last brought up to date: its reflog time, else the
    FETCH_HEAD mtime. That, not the time `git show` ran, is when its content was observed."""
    result = probe.run(key, ["bash", "-c", _FETCH_TIME, "fetch-time", str(repo), ref], timeout=15,
                       evidence=f"git -C {repo} reflog -n1 {ref}; stat FETCH_HEAD")
    if not result.get("ok"):
        return None
    fields = dict(line.partition("=")[::2] for line in result["stdout"].splitlines())
    times = []
    match = re.search(r"@\{([^}]+)\}", fields.get("reflog", ""))
    if match:
        try:
            times.append(datetime.fromisoformat(match.group(1)).astimezone(UTC))
        except ValueError:
            pass
    if fields.get("fetch_head_mtime", "").isdigit():
        times.append(datetime.fromtimestamp(int(fields["fetch_head_mtime"]), UTC))
    if not times:
        return None
    return max(times).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def ref_current(probe: Probe, key: str, repo: Path, local_ref: str,
                remote_sha: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """Compare a local ref with the remote's sha.

    Returns ``(local_sha_fact, is_current_fact, content_observed_at)``. Content read at the
    local sha was observed at the ls-remote time when the shas agree (the remote served that
    exact commit then); otherwise at the local ref's last fetch time.
    """
    local = _ref_sha(probe, f"{key}.local", repo, local_ref)
    if not is_known(local):
        return local, _carry(local, "derived"), None
    if not is_known(remote_sha):
        current = unknown(f"cannot compare local {local_ref} with the remote: {remote_sha.get('reason')}",
                          "derived", f"{local['evidence']} vs {remote_sha.get('evidence')}")
        return local, current, ref_fetch_time(probe, f"{key}.fetch-time", repo, local_ref)
    same = local["value"] == remote_sha["value"]
    current = known(same, "derived", f"{local_ref} {_short(local['value'])} vs remote "
                    f"{_short(remote_sha['value'])}", remote_sha["observed_at"])
    at = remote_sha["observed_at"] if same else ref_fetch_time(probe, f"{key}.fetch-time", repo, local_ref)
    return local, current, at


def restamp(facts: dict[str, dict[str, Any]], names: list[str], observed_at: str | None) -> None:
    """Give git-derived facts the time their content was actually current."""
    for name in names:
        fact = facts.get(name)
        if fact and observed_at:
            fact["observed_at"] = observed_at


def yaml_docs(text: str) -> list[dict[str, Any]]:
    if yaml is None:
        raise RuntimeError("PyYAML is not installed")
    return [doc for doc in yaml.safe_load_all(text) if isinstance(doc, dict)]


def manifest_files(probe: Probe, key: str, repo: Path, ref: str,
                   dirs: tuple[str, ...]) -> dict[str, Any]:
    """{path: text} for every YAML file under ``dirs`` at ``ref`` (SOPS secrets skipped)."""
    listing = git(probe, f"{key}.ls-tree", repo, "ls-tree", "-r", "--name-only", ref, *dirs)
    if not listing.get("ok"):
        return unknown(listing.get("error", "ls-tree failed"), "artifact", listing["evidence"],
                       listing.get("observed_at"))
    files: dict[str, str] = {}
    for index, path in enumerate(sorted(listing["stdout"].split())):
        if not path.endswith((".yaml", ".yml")) or ".secret." in path or path.endswith(".sops.yaml"):
            continue
        shown = git(probe, f"{key}.show.{index}", repo, "show", f"{ref}:{path}")
        if not shown.get("ok"):
            return unknown(f"cannot read {path} at {ref}: {shown.get('error')}", "artifact",
                           shown["evidence"], shown.get("observed_at"))
        files[path] = shown["stdout"]
    return known(files, "artifact", f"git:{repo.name}@{ref}:{','.join(dirs)}",
                 listing.get("observed_at"))


def declared_workloads(files: dict[str, str]) -> dict[str, Any]:
    """Deployments, CronJobs, Jobs and Flux Kustomizations declared in ``files``."""
    docs = []
    for path, text in sorted(files.items()):
        try:
            docs.extend((path, doc) for doc in yaml_docs(text))
        except Exception:  # noqa: BLE001 - a non-YAML-ish file is not a workload
            continue
    return _declared_workload_docs(docs)


def _declared_workload_docs(docs: Iterable[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    out: dict[str, Any] = {"deployments": {}, "cronjobs": {}, "jobs": {}, "kustomizations": {}}
    for path, doc in docs:
        kind, meta, spec = doc.get("kind"), doc.get("metadata") or {}, doc.get("spec") or {}
        name = meta.get("name")
        if kind == "Deployment":
            containers = spec.get("template", {}).get("spec", {}).get("containers", [])
            out["deployments"][name] = {
                "namespace": meta.get("namespace"), "replicas": spec.get("replicas", 1),
                "images": {c["name"]: c.get("image") for c in containers}, "path": path}
            annotations = meta.get("annotations") or {}
            if "appservice.kotona.app/work-schema" in annotations:
                # Retain only this explicitly modeled non-secret declaration.
                out["deployments"][name]["work_schema_annotation"] = annotations["appservice.kotona.app/work-schema"]
            if "appservice.kotona.app/work-migration-image-digest" in annotations:
                out["deployments"][name]["work_migration_image_annotation"] = annotations["appservice.kotona.app/work-migration-image-digest"]
        elif kind == "CronJob":
            out["cronjobs"][name] = {"suspend": bool(spec.get("suspend", False)), "path": path}
        elif kind == "Job":
            containers = spec.get("template", {}).get("spec", {}).get("containers", [])
            out["jobs"][name] = {"images": {c["name"]: c.get("image") for c in containers},
                                 "path": path}
        elif kind == "Kustomization" and "kustomize.toolkit.fluxcd.io" in str(doc.get("apiVersion")):
            out["kustomizations"][name] = {"suspend": bool(spec.get("suspend", False)),
                                           "path": path}
    return out


class CompositionUnavailable(ValueError):
    """A fixed, safe-to-record reason the local application build is inconclusive."""


_KUSTOMIZATION_FILES = ("kustomization.yaml", "kustomization.yml", "Kustomization")
_FLUX_APP_SPEC = {
    "path", "sourceRef", "interval", "retryInterval", "dependsOn", "prune",
    "suspend", "wait", "timeout", "healthChecks", "decryption",
}


def _cloud_app_root(text: str) -> Path:
    try:
        specs = [doc["spec"] for doc in yaml_docs(text)
                 if doc.get("kind") == "Kustomization"
                 and str(doc.get("apiVersion")).startswith("kustomize.toolkit.fluxcd.io/")
                 and (doc.get("metadata") or {}).get("name") == "vuoro-cloud-apps"
                 and (doc.get("metadata") or {}).get("namespace") == "flux-system"]
        spec, = specs
        source = spec["sourceRef"]
        root = Path(spec["path"])
        if (set(spec) - _FLUX_APP_SPEC or source.get("kind") != "GitRepository"
                or source.get("name") != "vuoro-cloud"
                or source.get("namespace", "flux-system") != "flux-system"
                or root.is_absolute() or ".." in root.parts or root.parts[:1] != ("clusters",)):
            raise ValueError("unsupported Flux application specification")
    except Exception as error:
        raise CompositionUnavailable("Flux application path or source cannot be established") from error
    return root


def _regular_archive_member(member: tarfile.TarInfo, target: str) -> tarfile.TarInfo | None:
    if not (member.isdir() or member.isreg()):
        raise CompositionUnavailable("release archive contains a non-regular entry")
    return tarfile.data_filter(member, target)


def _check_local_kustomizations(tree: Path, root: Path) -> None:
    """Validate resource references before the renderer can resolve remote bases."""
    visiting: set[Path] = set()
    visited: set[Path] = set()

    def visit(directory: Path) -> None:
        if directory in visiting:
            raise ValueError("resource cycle")
        if directory in visited:
            return
        kustomization, = [directory / name for name in _KUSTOMIZATION_FILES
                          if (directory / name).is_file()]
        doc, = yaml_docs(kustomization.read_text())
        if doc.get("kind") not in ("Kustomization", "Component"):
            raise ValueError("unexpected Kustomize document")
        visiting.add(directory)
        for field in ("resources", "bases", "components"):
            paths = doc.get(field, [])
            if not isinstance(paths, list):
                raise ValueError("invalid resource paths")
            for value in paths:
                resource = Path(value)
                candidate = (directory / resource).resolve()
                if (resource.is_absolute() or not candidate.is_relative_to(tree)
                        or not candidate.exists()):
                    raise ValueError("resource not in the archived tree")
                if candidate.is_dir():
                    visit(candidate)
        visiting.remove(directory)
        visited.add(directory)

    try:
        visit(root)
    except Exception as error:
        raise CompositionUnavailable("Kustomize resources are not a complete local tree") from error


def _read_composed_workloads(result: dict[str, Any]) -> dict[str, Any]:
    data = _json_out(result)
    if (not isinstance(data, dict) or not isinstance(data.get("deployments"), dict)
            or not data["deployments"] or not isinstance(data.get("cronjobs"), dict)):
        raise ValueError("no complete composed workload inventory")
    for name, dep in data["deployments"].items():
        if (not is_dns1123(name) or not isinstance(dep, dict)
                or type(dep.get("replicas")) is not int or dep["replicas"] < 0
                or not isinstance(dep.get("images"), dict) or not dep["images"]
                or any(not isinstance(image, str) or not image for image in dep["images"].values())):
            raise ValueError("invalid composed deployment")
    for name, cron in data["cronjobs"].items():
        if not is_dns1123(name) or not isinstance(cron, dict) or type(cron.get("suspend")) is not bool:
            raise ValueError("invalid composed CronJob")
    return data


def _compose_cloud_workloads(repo: Path, commit: str, *,
                             allowed: Callable[[float], float] = float) -> dict[str, Any]:
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise CompositionUnavailable("release commit is not a verified Git SHA")
    if not callable(getattr(tarfile, "data_filter", None)):
        raise CompositionUnavailable("safe tar extraction is unavailable in this Python")
    source = VUORO_CLOUD["flux_source_file"]
    raw = subprocess.run(["git", "-C", str(repo), "show", f"{commit}:{source}"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         check=False, timeout=allowed(30))
    if raw.returncode:
        raise CompositionUnavailable("cannot read the Flux application spec at the release commit")
    root = _cloud_app_root(raw.stdout.decode("utf-8"))
    archive = subprocess.run(["git", "-C", str(repo), "archive", commit, "--",
                              VUORO_CLOUD["apps_dir"], str(root)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             check=False, timeout=allowed(30))
    if archive.returncode:
        raise CompositionUnavailable("cannot export the Flux application tree at the release commit")
    with tempfile.TemporaryDirectory(prefix="estate-cloud-apps-") as tmp:
        tree = Path(tmp).resolve()
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as exported:
            exported.extractall(tree, filter=_regular_archive_member)
        _check_local_kustomizations(tree, tree / root)
        rendered = subprocess.run(
            ["kubectl", "kustomize", str(tree / root), "--enable-alpha-plugins=false",
             "--enable-helm=false", "--load-restrictor=LoadRestrictionsRootOnly"], cwd=tree,
            env={**os.environ, "GIT_ALLOW_PROTOCOL": "", "KUBECONFIG": os.devnull},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=False, timeout=allowed(45))
        if rendered.returncode:
            raise CompositionUnavailable("local Kustomize application build failed")
        # Parse before Probe redacts text and before any recording. No raw rendered
        # manifest, stderr, YAML parser error, Secret, or env data leaves this function.
        try:
            docs = yaml_docs(rendered.stdout.decode("utf-8"))
            workload_docs = [doc for doc in docs if doc.get("kind") in ("Deployment", "CronJob")]
            identities = [(doc["kind"], doc["metadata"]["name"]) for doc in workload_docs]
            if len(set(identities)) != len(identities):
                raise ValueError("workload names are ambiguous")
            workloads = _declared_workload_docs((str(root), doc) for doc in workload_docs)
            if not workloads["deployments"] or any(not dep["images"] for dep in workloads["deployments"].values()):
                raise ValueError("missing deployments or images")
        except Exception as error:
            raise CompositionUnavailable("composed application workload inventory is incomplete") from error
        return {"deployments": {
            name: {field: deploy[field] for field in ("replicas", "images")}
            for name, deploy in workloads["deployments"].items()
        }, "cronjobs": {
            name: {"suspend": cron["suspend"]} for name, cron in workloads["cronjobs"].items()
        }}


# ---------------------------------------------------------------- kubectl


DNS1123 = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")


def is_dns1123(name: Any) -> bool:
    return isinstance(name, str) and len(name) <= 253 and DNS1123.fullmatch(name) is not None


def kget(probe: Probe, key: str, kubeconfig: Path, resource: str, namespace: str,
         names: tuple[str, ...] = ()) -> dict[str, Any]:
    """``kubectl get RESOURCE -n NS -o json -- NAMES``; names and namespace must be DNS-1123,
    and come after ``--`` so a name can never be read as a flag."""
    bad = [n for n in (namespace, *names) if not is_dns1123(n)]
    argv = ["kubectl", "get", resource, "-n", namespace, "-o", "json", "--request-timeout=15s"]
    if names:
        argv += ["--", *names]
    evidence = f"KUBECONFIG={kubeconfig} {' '.join(argv)}"
    if bad:
        return {"ok": False, "error": f"refusing non-DNS-1123 name(s) {bad!r}", "observed_at": None,
                "evidence": evidence}
    return probe.run(key, argv, env={"KUBECONFIG": str(kubeconfig)}, timeout=40, transform=_minimize_k8s,
                     evidence=evidence)


def running_workloads(probe: Probe, prefix: str, kubeconfig: Path, namespace: str,
                      kustomizations: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    facts: dict[str, dict[str, Any]] = {}
    deploys = kget(probe, f"{prefix}.deploy", kubeconfig, "deployments", namespace)
    facts["deployments"] = from_probe(deploys, "cluster", lambda r: {
        d["metadata"]["name"]: {
            "replicas": d["spec"].get("replicas", 1),
            "ready": d.get("status", {}).get("readyReplicas", 0),
            "updated": d.get("status", {}).get("updatedReplicas", 0),
            "available": d.get("status", {}).get("availableReplicas", 0),
            "images": {c["name"]: c["image"] for c in d["spec"]["template"]["spec"]["containers"]},
        } for d in _json_out(r)["items"]})
    pods = kget(probe, f"{prefix}.pods", kubeconfig, "pods", namespace)

    def parse_pods(r: dict[str, Any]) -> list[dict[str, Any]]:
        rows = []
        for pod in _json_out(r)["items"]:
            owner = (pod["metadata"].get("ownerReferences") or [{}])[0].get("kind")
            if owner == "Job":
                continue  # completed migration/backup pods are not the serving runtime
            for status in pod.get("status", {}).get("containerStatuses", []):
                rows.append({"pod": pod["metadata"]["name"], "container": status["name"],
                             "image_id": digest_of(status.get("imageID")) or status.get("imageID"),
                             "ready": bool(status.get("ready")),
                             "phase": pod.get("status", {}).get("phase")})
        return rows

    facts["pod_images"] = from_probe(pods, "cluster", parse_pods)
    cron = kget(probe, f"{prefix}.cronjobs", kubeconfig, "cronjobs", namespace)
    facts["cronjobs"] = from_probe(cron, "cluster", lambda r: {
        c["metadata"]["name"]: {"suspend": bool(c["spec"].get("suspend", False)),
                                "last_schedule": c.get("status", {}).get("lastScheduleTime")}
        for c in _json_out(r)["items"]})
    jobs = kget(probe, f"{prefix}.jobs", kubeconfig, "jobs", namespace)

    def parse_jobs(r: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for job in _json_out(r)["items"]:
            conds = {c["type"]: c["status"] for c in job.get("status", {}).get("conditions", [])}
            containers = job["spec"]["template"]["spec"]["containers"]
            status = job.get("status", {})
            out[job["metadata"]["name"]] = {
                "complete": conds.get("Complete") == "True", "failed": conds.get("Failed") == "True",
                "active": int(status.get("active") or 0), "started": bool(status.get("startTime")),
                "images": {c["name"]: c["image"] for c in containers}}
        return out

    facts["jobs"] = from_probe(jobs, "cluster", parse_jobs)
    # Named, so neither unrelated apps nor their (large) inventories are fetched.
    ks = kget(probe, f"{prefix}.kustomizations", kubeconfig,
              "kustomizations.kustomize.toolkit.fluxcd.io", "flux-system", tuple(kustomizations))

    def parse_ks(r: dict[str, Any]) -> dict[str, Any]:
        out = {}
        doc = _json_out(r)
        for item in doc.get("items", [doc] if doc.get("kind") == "Kustomization" else []):
            name = item["metadata"]["name"]
            conds = {c["type"]: c for c in item.get("status", {}).get("conditions", [])}
            ready = conds.get("Ready", {})
            out[name] = {"suspend": bool(item["spec"].get("suspend", False)),
                         "ready": ready.get("status"), "reason": ready.get("reason"),
                         "last_applied_revision": item.get("status", {}).get("lastAppliedRevision")}
        return out

    facts["kustomizations"] = from_probe(ks, "cluster", parse_ks)
    return facts


def held_from_running(running: dict[str, dict[str, Any]],
                      declared: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Suspended Kustomizations/CronJobs and scaled-down Deployments, with declared intent."""
    held: dict[str, dict[str, Any]] = {}
    ks = running.get("kustomizations")
    if is_known(ks):
        held["suspended_kustomizations"] = known(
            sorted(n for n, v in ks["value"].items() if v["suspend"]), "cluster", ks["evidence"],
            ks["observed_at"])
    else:
        held["suspended_kustomizations"] = _carry(ks, "cluster")
    cron = running.get("cronjobs")
    if is_known(cron):
        declared_cron = (declared or {}).get("cronjobs", {})
        held["suspended_cronjobs"] = known(
            [{"name": n, "declared_suspend": declared_cron.get(n, {}).get("suspend")}
             for n, v in sorted(cron["value"].items()) if v["suspend"]],
            "cluster", cron["evidence"], cron["observed_at"])
    else:
        held["suspended_cronjobs"] = _carry(cron, "cluster")
    deploys = running.get("deployments")
    if is_known(deploys) and declared is not None:
        declared_deploys = declared.get("deployments", {})
        held["scaled_below_declared"] = known(
            [{"name": n, "replicas": v["replicas"],
              "declared": declared_deploys.get(n, {}).get("replicas")}
             for n, v in sorted(deploys["value"].items())
             if n in declared_deploys and v["replicas"] < declared_deploys[n]["replicas"]],
            "cluster", deploys["evidence"], deploys["observed_at"])
    else:
        held["scaled_below_declared"] = _carry(deploys, "cluster",
                                               "declared replicas unknown" if declared is None else None)
    return held


def _carry(fact: dict[str, Any] | None, source: str, extra: str | None = None) -> dict[str, Any]:
    if fact is None:
        return unknown(extra or "input not observed", source, "n/a")
    reason = fact.get("reason") or extra or "input unknown"
    return unknown(reason, source, fact["evidence"], fact.get("observed_at"))


# ---------------------------------------------------------------- receipts


def _minimize_receipt(text: str) -> str:
    doc = json.loads(text)
    keep = {k: doc.get(k) for k in ("schema_version", "context_id", "depth", "implementation_sha")}
    keep["claims"] = [{"result": c.get("result")} for c in doc.get("claims", [])]
    return json.dumps(keep, sort_keys=True)


def receipts_at(probe: Probe, key: str, repo: Path, ref: str, directory: str,
                match: Callable[[dict[str, Any]], bool] = lambda _: True) -> dict[str, Any]:
    listing = git(probe, f"{key}.ls-tree", repo, "ls-tree", "--name-only", ref, f"{directory}/")
    if not listing.get("ok"):
        return unknown(listing.get("error", "ls-tree failed"), "artifact", listing["evidence"],
                       listing.get("observed_at"))
    rows = []
    for index, path in enumerate(sorted(p for p in listing["stdout"].split() if p.endswith(".json"))):
        shown = git(probe, f"{key}.show.{index}", repo, "show", f"{ref}:{path}",
                    transform=_minimize_receipt)
        try:
            doc = json.loads(shown["stdout"])
        except (KeyError, ValueError):
            continue
        if doc.get("schema_version") != "verification-result/v1" or not match(doc):
            continue
        results = Counter(str(c.get("result")) for c in doc.get("claims", []))
        rows.append({"path": f"{repo.name}:{path}", "context_id": doc.get("context_id"),
                     "depth": doc.get("depth"), "implementation_sha": doc.get("implementation_sha"),
                     "claims": dict(sorted(results.items()))})
    return known(rows, "artifact", f"git:{repo.name}@{ref}:{directory}/*.json",
                 listing.get("observed_at"))


# ---------------------------------------------------------------- vuoro-shared


def _ref_sha(probe: Probe, key: str, repo: Path, ref: str) -> dict[str, Any]:
    result = git(probe, key, repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    return from_probe(result, "artifact", lambda r: r["stdout"].strip())


def _semver_key(version: str) -> tuple:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?", version)
    if not match:
        raise ValueError(version)
    core = tuple(int(match.group(i)) for i in (1, 2, 3))
    pre = match.group(4)
    if pre is None:
        return core + (1, ())
    parts = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split("."))
    return core + (0, parts)


def semver_in_range(version: str, constraint: str) -> bool:
    """Supports the ``>=A <B`` form Flux GitRepository refs use here."""
    try:
        key = _semver_key(version)
    except ValueError:
        return False
    for op, bound in re.findall(r"(>=|<=|<|>|=)\s*(\S+)", constraint):
        other = _semver_key(bound)
        ok = {">=": key >= other, "<=": key <= other, "<": key < other,
              ">": key > other, "=": key == other}[op]
        if not ok:
            return False
    return True


_ROLLBACK_HEADING = re.compile(
    r"^#{1,6}\s+(?:failure\s+and\s+)?rollback\s*\((forward[- ]only|reversible)\)\s*$", re.I)


def parse_rollback_marker(text: str) -> tuple[bool | None, int | None, str | None]:
    """The structured rollback marker of a cutover runbook.

    Recognised, in order:

    * YAML front matter ``rollback: forward-only`` or ``rollback: reversible``;
    * a Markdown heading, outside code fences, whose whole text is ``Rollback (forward only)``,
      ``Failure and rollback (forward only)`` or the ``(reversible)`` form.

    Anything else, including prose such as "this is not forward only", is no marker, and
    the caller reports ``unknown``. Returns ``(forward_only, line_number, line)``.
    """
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for number, line in enumerate(lines[1:], 2):
            if line.strip() == "---":
                break
            match = re.fullmatch(r"\s*rollback\s*:\s*[\"']?(forward-only|reversible)[\"']?\s*", line)
            if match:
                return match.group(1) == "forward-only", number, line.strip()
    fenced = False
    for number, line in enumerate(lines, 1):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        match = _ROLLBACK_HEADING.match(line.strip())
        if match:
            return match.group(1).lower().replace("-", " ") == "forward only", number, line.strip()
    return None, None, None


def _forward_only_runbook(probe: Probe, repo: Path, ref: str, schema: int, *, operational: bool = False) -> dict[str, Any]:
    path = (f"docs/runbooks/vuoro-work{schema}-cutover.md" if operational
            else f"docs/runbooks/sprintctl-work-schema-v{schema}-cutover.md")
    shown = git(probe, "vuoro-shared.runbook", repo, "show", f"{ref}:{path}")
    where = f"git:{repo.name}@{_short(ref)}:{path}"
    if not shown.get("ok"):
        return unknown(f"no schema-{schema} cutover runbook at {_short(ref)}: {shown.get('error')}",
                       "document", where, shown.get("observed_at"))
    value, number, line = parse_rollback_marker(shown["stdout"])
    if value is None:
        return unknown("the runbook carries no structured rollback marker (front matter `rollback:` or "
                       "a `Rollback (forward only|reversible)` heading)", "document", where,
                       shown.get("observed_at"))
    return known(value, "document", f"{where}:{number}: {line}", shown.get("observed_at"))


# -------------------------------------------------------------- shared gate helpers


def holds_check(h: dict[str, Any], names: tuple[str, ...]) -> tuple[bool | None, str]:
    """No hold may be unknown or present. A CronJob suspended because Git declares it
    suspended (break-glass jobs) is intent, not a hold."""
    for name in names:
        if (why := _need(h.get(name))):
            return None, f"{name}: {why}"
    present = []
    for name in names:
        value = h[name]["value"]
        if name == "suspended_cronjobs":
            value = [c["name"] for c in value if c.get("declared_suspend") is not True]
        if value:
            present.append(f"{name}={value}")
    return not present, "holds present: " + "; ".join(present)


def current_check(fact: dict[str, Any] | None, what: str) -> tuple[bool | None, str]:
    """Desired state read from a stale local ref is not desired state: unknown, not a pass."""
    if (why := _need(fact)):
        return None, f"{what}: {why}"
    if not fact["value"]:
        return None, f"{what} is behind the remote ({fact['evidence']}); rerun with --fetch"
    return True, ""


# -------------------------------------------------------------- vuoro-shared


def collect_vuoro_shared(probe: Probe, *, fetch: bool) -> dict[str, Any]:
    cfg = VUORO_SHARED
    repo = cfg["repo"]
    if fetch:
        git(probe, "vuoro-shared.fetch", repo, "fetch", "--quiet", "origin", "main", timeout=60)
        git(probe, "vuoro-shared.fetch-service", cfg["service_repo"], "fetch", "--quiet", "origin",
            "main", timeout=60)
    desired: dict[str, Any] = {}
    desired["deploying_repo_main_sha"] = ls_remote_head(probe, "vuoro-shared.ls-remote",
                                                        cfg["remote_url"])
    local, current, content_at = ref_current(probe, "vuoro-shared.manifest-ref", repo, "origin/main",
                                             desired["deploying_repo_main_sha"])
    desired["manifest_ref_sha"] = local
    desired["manifest_ref_is_remote_main"] = current
    ref = local["value"] if is_known(local) else "origin/main"
    files = manifest_files(probe, "vuoro-shared.manifests", repo, ref, cfg["app_dirs"])
    declared = None
    git_facts = ["manifest_ref_sha"]
    if is_known(files):
        declared = declared_workloads(files["value"])
        ev, at = files["evidence"], files["observed_at"]
        deploy = declared["deployments"].get(cfg["deployment"])
        if deploy:
            image = next(iter(deploy["images"].values()))
            evidence = f"git:{repo.name}@{_short(ref)}:{deploy['path']}"
            desired["image"] = known(image, "artifact", evidence, at)
            desired["image_digest"] = known(digest_of(image), "artifact", evidence, at)
            desired["replicas"] = known(deploy["replicas"], "artifact", evidence, at)
        else:
            desired["image"] = unknown(f"Deployment {cfg['deployment']} not declared", "artifact", ev, at)
        desired["kustomizations"] = known(declared["kustomizations"], "artifact", ev, at)
        migrations = sorted(
            ((int(m.group(1)), name) for name in declared["jobs"]
             if (m := re.fullmatch(r"vuoro-work-migrate-v(\d+)", name))), reverse=True)
        if migrations:
            schema, job = migrations[0]
            job_path = declared["jobs"][job]["path"]
            asserted = re.search(r"CURRENT_SCHEMA_VERSION\s*==\s*(\d+)", files["value"][job_path])
            evidence = f"git:{repo.name}@{_short(ref)}:{job_path}"
            desired["migration_job"] = known(job, "artifact", evidence, at)
            desired["migration_job_image_digest"] = known(
                digest_of(next(iter(declared["jobs"][job]["images"].values()))), "artifact", evidence, at)
            desired["work_schema_pin"] = known(
                int(asserted.group(1)) if asserted else schema, "artifact",
                evidence + (" (CURRENT_SCHEMA_VERSION assertion)" if asserted else " (job name)"), at)
        else:
            desired["work_schema_pin"] = unknown("no vuoro-work-migrate-vN Job declared", "artifact", ev, at)
        if deploy and "work_schema_annotation" in deploy:
            annotation = deploy["work_schema_annotation"]
            evidence = f"git:{repo.name}@{_short(ref)}:{deploy['path']} (work-schema annotation)"
            desired["work_schema_pin_source"] = known("deployment-annotation", "artifact", evidence, at)
            if isinstance(annotation, str) and re.fullmatch(r"[1-9][0-9]{0,5}", annotation):
                desired["work_schema_pin"] = known(int(annotation), "artifact", evidence, at)
            else:
                desired["work_schema_pin"] = unknown("malformed explicit Work schema annotation", "artifact", evidence, at)
            git_facts.append("work_schema_pin_source")
        if deploy and "work_migration_image_annotation" in deploy:
            annotation = deploy["work_migration_image_annotation"]
            evidence = f"git:{repo.name}@{_short(ref)}:{deploy['path']} (work-migration-image-digest annotation)"
            desired["work_migration_image_pin"] = (
                known(annotation, "artifact", evidence, at)
                if isinstance(annotation, str) and DIGEST.fullmatch(annotation)
                else unknown("malformed explicit Work migration image digest", "artifact", evidence, at))
            git_facts.append("work_migration_image_pin")
        git_facts += ["image", "image_digest", "replicas", "kustomizations", "migration_job",
                      "migration_job_image_digest", "work_schema_pin"]
    else:
        for name in ("image", "image_digest", "work_schema_pin", "kustomizations", "migration_job"):
            desired[name] = _carry(files, "artifact")
    restamp(desired, git_facts, content_at)
    tags = ls_remote_tags(probe, "vuoro-shared.service-tags", cfg["service_remote_url"])
    if is_known(tags):
        versions = [t for t in tags["value"] if t.startswith(cfg["service_tag_prefix"])]
        newest = max(versions, key=lambda t: _semver_key(t[len(cfg["service_tag_prefix"]):]),
                     default=None)
        desired["newest_service_release_tag"] = (
            known(newest, "live-api", tags["evidence"], tags["observed_at"]) if newest
            else unknown("no vuoro-service-v* tags", "live-api", tags["evidence"], tags["observed_at"]))
    else:
        desired["newest_service_release_tag"] = _carry(tags, "live-api")

    ks_names = tuple(declared["kustomizations"]) if declared else ("vuoro-shared", "vuoro-shared-db")
    running = running_workloads(probe, "vuoro-shared", cfg["kubeconfig"], cfg["namespace"], ks_names)
    pods = running["pod_images"]
    if is_known(pods):
        serving = [p for p in pods["value"] if p["pod"].startswith(cfg["deployment"] + "-")]
        running["image_digests"] = known(sorted({p["image_id"] for p in serving}), "cluster",
                                         pods["evidence"], pods["observed_at"])
    else:
        running["image_digests"] = _carry(pods, "cluster")

    usable: dict[str, Any] = {}
    hs = probe.http("vuoro-shared.handshake", cfg["endpoint"] + "/api/meta/v1/handshake",
                    headers={PROTOCOL_HEADER: str(CLIENT_PROTOCOL)})
    usable["handshake"] = from_probe(hs, "live-api", lambda r: _handshake_summary(_json_out(r)))
    cat = probe.http("vuoro-shared.catalog", cfg["endpoint"] + "/api/catalog/v1",
                     headers={PROTOCOL_HEADER: str(CLIENT_PROTOCOL)}, transform=_minimize_catalog)
    usable["catalog"] = from_probe(cat, "live-api", lambda r: _catalog_summary(_json_out(r), r))
    usable["work_schema_version"] = unknown(
        "the handshake reports work compatibility state, not the numeric schema version; the "
        "number is observable only through a database role (sprintctl remote-schema check), "
        "which this read-only report does not hold", "live-api", hs.get("evidence", "n/a"),
        hs.get("observed_at"))

    held = held_from_running(running, declared)
    document = {}
    if is_known(desired.get("work_schema_pin")):
        document["schema_forward_only"] = _forward_only_runbook(probe, repo, ref,
                                                                desired["work_schema_pin"]["value"],
                                                                operational=_explicit_work_pin(desired))
        restamp(document, ["schema_forward_only"], content_at)
    else:
        document["schema_forward_only"] = _carry(desired.get("work_schema_pin"), "document")
    service_at = ref_fetch_time(probe, "vuoro-shared.receipts.vuoro.fetch-time", cfg["service_repo"],
                                "origin/main")
    receipts = {
        "appservice": receipts_at(probe, "vuoro-shared.receipts.appservice", repo, ref,
                                  "verification/results",
                                  lambda d: "vuoro" in str(d.get("context_id", "")) or
                                  "shared" in str(d.get("context_id", ""))),
        "vuoro": receipts_at(probe, "vuoro-shared.receipts.vuoro", cfg["service_repo"], "origin/main",
                             "verification/results"),
    }
    restamp(receipts, ["appservice"], content_at)
    restamp(receipts, ["vuoro"], service_at)
    env = {"id": "vuoro-shared", "kind": "cluster", "desired": desired, "running": running,
           "usable": usable, "held": held, "document": document, "receipts": receipts}
    env["gate"] = derive_vuoro_shared_gate(env)
    return env


def _handshake_summary(doc: dict[str, Any]) -> dict[str, Any]:
    compat = doc.get("compatibility") or {}
    return {
        "environment": (doc.get("environment") or {}).get("name"),
        "service_version": doc.get("service_version"),
        "service_release": (doc.get("service_release") or {}).get("version"),
        "schema_versions": doc.get("schema_versions"),
        "client_protocol": doc.get("client_protocol"),
        "catalog_revision": doc.get("catalog_revision"),
        "compatibility": compat.get("state"),
        "domains": {k: {"state": v.get("state"), "schema_version": v.get("schema_version"),
                        "reason": v.get("reason")} for k, v in (compat.get("domains") or {}).items()},
    }


def _catalog_summary(doc: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    ops = doc["operations"]
    return {"schema_version": doc.get("schema_version"), "revision": doc.get("revision"),
            "etag": (result.get("headers") or {}).get("etag"), "operation_count": len(ops),
            "by_domain": dict(sorted(Counter(o.get("owning_domain") for o in ops).items()))}


def _read_credential(path: Path, label: str) -> tuple[str | None, str | None]:
    """Read a private, regular credential file without following links or blocking."""
    fd = None
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(path, flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode): return None, f"{label} is not a regular file"
        if info.st_mode & 0o077: return None, f"{label} file is group/world readable"
        if info.st_uid != os.getuid(): return None, f"{label} file is not owned by the current user"
        chunks = []
        size = 0
        while size <= 4096:
            chunk = os.read(fd, min(4097 - size, 4097))
            if not chunk: break
            chunks.append(chunk); size += len(chunk)
        if size > 4096: return None, f"{label} exceeds 4096 bytes"
        token = b"".join(chunks).decode("utf-8")
    except OSError as error:
        if error.errno == errno.ELOOP: return None, f"{label} path is a symlink"
        return None, f"{label} is unreadable"
    except UnicodeError:
        return None, f"{label} is unreadable"
    finally:
        if fd is not None: os.close(fd)
    token = token.rstrip("\r\n")
    if not token: return None, f"{label} is empty"
    if not token.isascii(): return None, f"{label} contains non-ASCII characters"
    if not token.isprintable() or any(ch.isspace() for ch in token):
        return None, f"{label} contains whitespace or control characters"
    return token, None


def _workspace_credential(profile_path: Path) -> tuple[str | None, str | None]:
    """Resolve and read the profile-designated workspace bearer token."""
    try:
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, "workspace credential is unreadable: profile record could not be read"
    ref = profile.get("credential_ref") if isinstance(profile, dict) else None
    if not isinstance(ref, str) or not (ref.startswith("file:~/") or ref.startswith("file:/")):
        return None, "no workspace credential designated in the profile record"
    path = Path(ref[5:]).expanduser()
    return _read_credential(path, "workspace credential")


def _cloud_handshake_fact(probe: Probe, profile_path: Path, endpoint: str,
                          token: str | None = None, token_reason: str | None = None) -> dict[str, Any]:
    evidence = f"GET {endpoint}/api/meta/v1/handshake"
    if probe.replay:
        result = probe.http("vuoro-cloud.handshake", endpoint + "/api/meta/v1/handshake")
    else:
        if token is None and token_reason is None:
            token, token_reason = _workspace_credential(profile_path)
        reason = token_reason
        if reason:
            return unknown(reason, "live-api", evidence)
        result = probe.http(
            "vuoro-cloud.handshake", endpoint + "/api/meta/v1/handshake",
            headers={PROTOCOL_HEADER: str(CLIENT_PROTOCOL), "User-Agent": VUORO_CLOUD_USER_AGENT},
            secret_headers={"Authorization": f"Bearer {token}"})
    if not result.get("ok"):
        return unknown(f"workspace handshake was not observed: {redact(result.get('error') or 'request failed')}",
                       "live-api", result.get("evidence", evidence), result.get("observed_at"))
    def summarize(probe_result):
        doc = _json_out(probe_result)
        summary = _handshake_summary(doc)
        environment = doc.get("environment") or {}
        summary["environment"] = environment.get("id") or environment.get("name")
        return summary
    return from_probe(result, "live-api", summarize)


def _short(sha: str | None) -> str:
    return (sha or "?")[:12]


def _gate(checks: list[tuple[str, Callable[[], tuple[bool | None, str]]]],
          inputs: list[str], notes: list[str] | None = None, notes_at: str | None = None) -> dict[str, Any]:
    """Walk ordered checks; the first blocking (or unevaluable) one is the next gate.
    ``notes`` (e.g. held-by-design tenants) are appended only when the gate stops at check
    ``notes_at`` or nothing blocks, where they explain the result; other gates stay terse."""
    evidence = "derived from " + ", ".join(inputs)
    tail = "".join(f"; {n}" for n in notes or [])
    extra = {"notes": list(notes)} if notes else {}
    for name, check in checks:
        here = name == notes_at
        try:
            passed, detail = check()
        except (KeyError, TypeError) as error:
            passed, detail = None, f"input missing: {error}"
        if passed is None:
            return unknown(f"cannot evaluate gate {name!r}: {detail}{tail if here else ''}", "derived", evidence)
        if not passed:
            return known({"gate": name, "detail": detail + (tail if here else ""), **(extra if here else {})},
                         "derived", evidence, None)
    return known({"gate": "none", "detail": "all gate checks passed" + tail, **extra},
                 "derived", evidence, None)


def _need(*facts: dict[str, Any] | None) -> str | None:
    for fact in facts:
        if not is_known(fact):
            return (fact or {}).get("reason") or "input not observed"
    return None


SHARED_HOLDS = ("suspended_kustomizations", "suspended_cronjobs", "scaled_below_declared")


_SHARED_MIGRATION_NAME = re.compile(r"vuoro-work-migrate-v([1-9][0-9]*)(?:-[a-z0-9][a-z0-9-]*)?")


def _explicit_work_pin(desired: dict[str, Any]) -> bool:
    mark = desired.get("work_schema_pin_source")
    return is_known(mark) and mark["value"] == "deployment-annotation"


def _current_shared_migration(env: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Return job, image digest and unknown reason; no numeric database claim.

    Operational jobs can have unique attempt suffixes and are not replayed
    by Flux. An explicit desired schema pin supersedes historical Git job
    names but does not itself prove that a migration ran.
    """
    d, r = env["desired"], env["running"]
    if not _explicit_work_pin(d):
        if (why := _need(d.get("migration_job"))):
            return None, None, why
        digest = d.get("migration_job_image_digest")
        return d["migration_job"]["value"], digest["value"] if is_known(digest) else None, None
    if (why := _need(d.get("work_schema_pin"), d.get("image_digest"), r.get("jobs"))):
        return None, None, why
    target = d["work_schema_pin"]["value"]
    newer = sorted(name for name in r["jobs"]["value"]
                   if (match := _SHARED_MIGRATION_NAME.fullmatch(name)) and int(match.group(1)) > target)
    if newer:
        return None, None, f"observed newer migration Job(s) {', '.join(newer)} than explicit desired Work schema {target}"
    candidates = [(name, value) for name, value in r["jobs"]["value"].items()
                  if (match := _SHARED_MIGRATION_NAME.fullmatch(name))
                  and int(match.group(1)) == target]
    if len(candidates) != 1:
        return None, None, f"explicit desired Work schema {target} requires exactly one observed current migration Job; found {len(candidates)}"
    name, state = candidates[0]
    images = state.get("images", {})
    digests = [digest_of(image) for image in images.values()]
    # With no separate pin, the migration image must still bind the
    # desired rollout image. A reviewed image-only rollout can explicitly
    # retain a different, already qualified migration image.
    expected = d["image_digest"]["value"]
    if "work_migration_image_pin" in d:
        if (why := _need(d["work_migration_image_pin"])):
            return None, None, why
        expected = d["work_migration_image_pin"]["value"]
    if len(digests) != 1 or digests[0] != expected:
        return None, None, "observed current migration Job image does not bind the desired migration image"
    return name, digests[0], None


def migration_state(env: dict[str, Any]) -> tuple[str | None, str]:
    """State of the declared schema migration: ``committed``, ``pending`` (not started, so the
    change can still be cancelled), ``running``, ``failed``, or ``None`` when unknown.

    A Job that is gone from the cluster (TTL-deleted) is not evidence of anything by itself;
    it counts as committed only when the migration image is what serves and the live
    handshake reports work compatibility ``compatible``.
    """
    d, r, u = env["desired"], env["running"], env["usable"]
    if (why := _need(r.get("jobs"))):
        return None, why
    job, migration_digest, why = _current_shared_migration(env)
    if why:
        return None, why
    state = r["jobs"]["value"].get(job)
    if state is None:
        if migration_digest and not _need(u.get("handshake"), r.get("image_digests")):
            work = (u["handshake"]["value"].get("domains") or {}).get("work", {})
            if (work.get("state") == "compatible"
                    and r["image_digests"]["value"] == [migration_digest]):
                return "committed", (f"Job {job} is absent from the cluster, but its image serves and the "
                                     "live handshake reports work compatibility 'compatible'")
        return None, (f"migration Job {job} is not in the cluster (TTL-deleted or never created) and the "
                      "handshake does not establish that its schema change committed")
    if state.get("failed"):
        return "failed", f"migration Job {job} Failed: the schema change is possibly partially applied"
    if state.get("complete"):
        return "committed", f"migration Job {job} Complete"
    if state.get("active"):
        return "running", f"migration Job {job} is running and may commit at any moment"
    if not state.get("started"):
        return "pending", f"migration Job {job} has not started"
    return None, f"migration Job {job} started but is neither active, Complete nor Failed"


def derive_vuoro_shared_gate(env: dict[str, Any]) -> dict[str, Any]:
    d, r, u, h = (env[k] for k in ("desired", "running", "usable", "held"))

    def flux_applied():
        if (why := _need(r.get("kustomizations"), d.get("deploying_repo_main_sha"))):
            return None, why
        want = d["deploying_repo_main_sha"]["value"]
        stale = {n: v["last_applied_revision"] for n, v in r["kustomizations"]["value"].items()
                 if not revision_is(v["last_applied_revision"], "main", want)}
        return not stale, f"Flux has not applied main {_short(want)}: {stale}"

    def ks_ready():
        if (why := _need(r.get("kustomizations"))):
            return None, why
        bad = {n: v["reason"] for n, v in r["kustomizations"]["value"].items() if v["ready"] != "True"}
        return not bad, f"Kustomization(s) not Ready: {bad}"

    def migration():
        state, detail = migration_state(env)
        if state is None:
            return None, detail
        return state == "committed", detail

    def rollout():
        if (why := _need(d.get("image_digest"), r.get("image_digests"), r.get("deployments"))):
            return None, why
        want, have = d["image_digest"]["value"], r["image_digests"]["value"]
        dep = r["deployments"]["value"].get(VUORO_SHARED["deployment"], {})
        ok = have == [want] and dep.get("ready") == dep.get("replicas") and dep.get("replicas", 0) > 0
        return ok, f"rollout incomplete: want {want}, pods run {have}, ready {dep.get('ready')}/{dep.get('replicas')}"

    def served():
        if (why := _need(u.get("handshake"), u.get("catalog"))):
            return None, why
        hs, cat = u["handshake"]["value"], u["catalog"]["value"]
        ok = hs["compatibility"] == "compatible" and hs["catalog_revision"] == cat["revision"]
        return ok, f"service not usable: compatibility={hs['compatibility']}, catalog revision match={hs['catalog_revision'] == cat['revision']}"

    gate = _gate([("desired-current", lambda: current_check(d.get("manifest_ref_is_remote_main"),
                                                            "local origin/main")),
                  ("holds", lambda: holds_check(h, SHARED_HOLDS)),
                  ("flux-applied", flux_applied), ("flux-ready", ks_ready),
                  ("schema-migration", migration), ("image-rollout", rollout),
                  ("served-compatibility", served)],
                 ["desired.manifest_ref_is_remote_main", *(f"held.{n}" for n in SHARED_HOLDS),
                  "running.kustomizations", "desired.deploying_repo_main_sha", "desired.migration_job", "desired.work_schema_pin",
                  "running.jobs", "desired.work_migration_image_pin", "desired.image_digest", "running.image_digests", "usable.handshake",
                  "usable.catalog"])
    return {"next_blocking_gate": gate, "recovery_class": derive_vuoro_shared_recovery(env)}


def derive_vuoro_shared_recovery(env: dict[str, Any]) -> dict[str, Any]:
    """Recovery class from facts, in this order: has the declared migration committed (if it
    has not started, the change can be cancelled; running, failed or unknowable is unknown),
    is that schema forward-only, and which image is serving relative to the desired one and
    the one that introduced the schema."""
    d, r, doc = env["desired"], env["running"], env["document"]
    inputs = ["desired.manifest_ref_is_remote_main", "desired.migration_job", "desired.work_schema_pin", "running.jobs",
              "usable.handshake", "document.schema_forward_only", "desired.migration_job_image_digest", "desired.work_migration_image_pin",
              "desired.image_digest", "running.image_digests"]
    evidence = "derived from " + ", ".join(inputs)
    # Desired state read from a stale (or uncomparable) local ref cannot ground a recovery.
    fresh, why_stale = current_check(d.get("manifest_ref_is_remote_main"), "local origin/main")
    if fresh is None:
        return unknown(why_stale, "derived", evidence)
    # A retained, completed GitOps Job is not necessarily the latest migration:
    # operational cutovers can leave newer Jobs in the namespace outside Flux.
    # Do not infer rollback compatibility from the older Job in that case.
    if not _need(d.get("migration_job"), r.get("jobs")):
        declared_job = d["migration_job"]["value"]
        declared_version = _SHARED_MIGRATION_NAME.fullmatch(declared_job)
        version = (d["work_schema_pin"]["value"] if _explicit_work_pin(d) and is_known(d.get("work_schema_pin"))
                   else int(declared_version.group(1)) if declared_version else None)
        if version is not None:
            newer_jobs = sorted(
                name for name in r["jobs"]["value"]
                if (match := _SHARED_MIGRATION_NAME.fullmatch(name))
                and int(match.group(1)) > version
            )
            if newer_jobs:
                reference = f"explicit Work schema {version}" if _explicit_work_pin(d) else declared_job
                return unknown(
                    f"observed newer migration Job(s) {', '.join(newer_jobs)} than declared "
                    f"{reference}; the declared migration cannot establish the current "
                    "schema or rollback compatibility",
                    "derived", evidence)
    state, detail = migration_state(env)
    if state is None or state in ("running", "failed"):
        return unknown(f"{detail}; no recovery class can be chosen until it is resolved", "derived", evidence)
    if state == "pending":
        return known({"class": "cancel", "basis": f"{detail}: revert the Git change and resume the "
                      "previous Kustomizations before it runs"}, "derived", evidence, None)
    if (why := _need(doc.get("schema_forward_only"), d.get("image_digest"), r.get("image_digests"))):
        return unknown(why, "derived", evidence)
    running, desired_digest = r["image_digests"]["value"], d["image_digest"]["value"]
    _, migration_digest, why = _current_shared_migration(env)
    if why or not migration_digest:
        return unknown(why or "migration image digest is not observed", "derived", evidence)
    if doc["schema_forward_only"]["value"]:
        if running == [migration_digest]:
            return known({"class": "forward-fix-or-restore",
                          "basis": f"{detail}; the runbook marks the schema forward-only and the serving "
                          "image introduced it, so every earlier image is incompatible: ship a compatible "
                          "forward image or perform a coordinated stopped-service restore"},
                         "derived", evidence, None)
        if running != [desired_digest]:
            return known({"class": "forward-fix-or-restore",
                          "basis": f"{detail} and the schema is forward-only; pods are not on the desired "
                          "image (rollout incomplete), and no image older than the migration may serve: "
                          "fix forward or restore"}, "derived", evidence, None)
        return known({"class": "image-revert",
                      "basis": f"{detail}; the serving image is newer than the migration image, and "
                      "reverting to the migration image is a compatible deployment"},
                     "derived", evidence, None)
    if running != [desired_digest]:
        return known({"class": "cancel", "basis": f"{detail}; the schema is reversible and the desired "
                      "image is not yet serving: revert the Git change"}, "derived", evidence, None)
    return known({"class": "image-revert", "basis": f"{detail}; the runbook marks the schema reversible"},
                 "derived", evidence, None)


# -------------------------------------------------------------- vuoro-cloud

_REPORT_CARD = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from vuoro_cloud.release import build_report_card\n"
    "args = json.load(sys.stdin)\n"
    "card = build_report_card(args['previous'], args['current'])\n"
    "card.pop('generated_at', None)\n"
    "print(json.dumps(card, sort_keys=True))\n"
)
_REPORT_CARD_PATHS = ("src/vuoro_cloud/__init__.py", "src/vuoro_cloud/release.py")


def _run_report_card(probe: Probe, repo: Path, tag: str, previous_tag: str,
                     previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """vuoro-cloud's release report card builder (behind scripts/release-report-card.py), taken
    from the release tag's own tree (git archive) and run as a recorded probe."""
    label = f"vuoro-cloud@{tag}:src/vuoro_cloud/release.py build_report_card({previous_tag} -> {tag})"
    with tempfile.TemporaryDirectory(prefix="estate-card-") as tmp:
        export = probe.run("vuoro-cloud.report-card-export",
                           ["bash", "-c", 'git -C "$1" archive "refs/tags/$2" -- "${@:4}" | tar -x -C "$3"',
                            "export", str(repo), tag, tmp, *_REPORT_CARD_PATHS], timeout=60,
                           evidence=f"git -C {repo} archive refs/tags/{tag} -- {' '.join(_REPORT_CARD_PATHS)}")
        if not export.get("ok"):
            return unknown(f"cannot export the report-card builder from {tag}: {export.get('error')}",
                           "artifact", export["evidence"], export.get("observed_at"))
        result = probe.run("vuoro-cloud.report-card", [sys.executable, "-I", "-c", _REPORT_CARD,
                                                       str(Path(tmp) / "src")],
                           stdin=json.dumps({"previous": previous, "current": current}), timeout=30,
                           evidence=label)
    return from_probe(result, "artifact", _json_out)


_COMPAT_KEYS = ("packages", "runtime", "tenant_schema", "client_protocol")


def _git_config(probe: Probe, key: str, repo: Path, name: str) -> str | None:
    result = git(probe, key, repo, "config", "--get", name)
    return result["stdout"].strip() if result.get("ok") else None


def _remote_for_url(probe: Probe, key: str, repo: Path, url: str) -> str | None:
    remotes = git(probe, key, repo, "remote", "-v")
    wanted = {url.rstrip("/"), url.rstrip("/").removesuffix(".git")}
    for line in remotes.get("stdout", "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].rstrip("/").removesuffix(".git") in wanted | {
                u.removesuffix(".git") for u in wanted}:
            return parts[0]
    return None


def _parse_flux_source(r: dict[str, Any]) -> dict[str, Any]:
    for doc in yaml_docs(r["stdout"]):
        if doc.get("kind") == "GitRepository":
            return {"url": doc["spec"]["url"], "ref": doc["spec"]["ref"]}
    raise ValueError("no GitRepository")


def _minimize_flux_source(text: str) -> str:
    """Keep only the GitRepository coordinates before probe redaction."""
    spec = _parse_flux_source({"stdout": text})
    return json.dumps({"kind": "GitRepository", "spec": spec})


def _tag_tree_fact(probe: Probe, key: str, repo: Path, tag: str, remote_tags: dict[str, Any]
                   ) -> tuple[dict[str, Any], str | None]:
    """Whether the local tag is the remote's tag (same commit) and when that was observed."""
    remote_sha = (known(remote_tags["value"].get(tag), "live-api", remote_tags["evidence"],
                        remote_tags["observed_at"]) if is_known(remote_tags) and tag in remote_tags["value"]
                  else _carry(remote_tags, "live-api", f"tag {tag} not on the remote"))
    local, current, at = ref_current(probe, key, repo, f"refs/tags/{tag}", remote_sha)
    if is_known(current) and not current["value"]:
        return unknown(f"local tag {tag} ({_short(local['value'])}) differs from the remote's "
                       f"({_short(remote_sha['value'])}): the tag was moved or re-signed; rerun with --fetch",
                       "derived", current["evidence"], current["observed_at"]), None
    if not is_known(current):
        hint = " (rerun with --fetch)" if not is_known(local) else ""
        return unknown(f"{current.get('reason')}{hint}", "derived", current["evidence"]), None
    return current, at


def collect_vuoro_cloud(probe: Probe, *, fetch: bool,
                        agentops_main: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = VUORO_CLOUD
    repo = cfg["repo"]
    desired: dict[str, Any] = {}
    canonical = _git_config(probe, "vuoro-cloud.canonical-remote", repo, "claude.canonicalRemote") or "origin"
    first = git(probe, "vuoro-cloud.flux-source.canonical", repo, "show",
                f"{canonical}/main:{cfg['flux_source_file']}", transform=_minimize_flux_source)
    source = from_probe(first, "artifact", _parse_flux_source)
    watched = None
    if is_known(source):
        url = source["value"]["url"]
        watched = _remote_for_url(probe, "vuoro-cloud.remotes", repo, url)
        desired["flux_watched_remote"] = (
            known({"remote": watched, "url": url, "canonical_remote": canonical}, "artifact",
                  f"git -C {repo} remote -v; claude.canonicalRemote={canonical}", source["observed_at"])
            if watched else unknown(f"no local remote tracks the Flux GitRepository url {url}", "artifact",
                                    f"git -C {repo} remote -v"))
        if fetch and watched:
            # --no-prune-tags: with fetch.pruneTags the fetch would delete local-only tags.
            git(probe, "vuoro-cloud.fetch", repo, "fetch", "--quiet", "--tags", "--no-prune-tags", watched,
                timeout=90)
        desired["deploying_repo_main_sha"] = ls_remote_head(probe, "vuoro-cloud.ls-remote", url)
        if watched and watched != canonical:
            # The constraint Flux applies is the one on the remote it watches.
            second = git(probe, "vuoro-cloud.flux-source.watched", repo, "show",
                         f"{watched}/main:{cfg['flux_source_file']}", transform=_minimize_flux_source)
            source = from_probe(second, "artifact", _parse_flux_source)
        if watched:
            _, current, at = ref_current(probe, "vuoro-cloud.watched-main", repo, f"{watched}/main",
                                         desired["deploying_repo_main_sha"])
            desired["flux_source_ref_is_remote_main"] = current
            restamp({"s": source}, ["s"], at)
        else:
            desired["flux_source_ref_is_remote_main"] = unknown(
                "the Flux source was read from the canonical remote, not the remote Flux watches",
                "derived", first["evidence"])
    desired["flux_source"] = source

    previous = None
    if is_known(source) and source["value"]["ref"].get("semver"):
        semver = source["value"]["ref"]["semver"]
        tags = ls_remote_tags(probe, "vuoro-cloud.tags", source["value"]["url"])
        eligible = (sorted((t for t in tags["value"] if semver_in_range(t, semver)), key=_semver_key)
                    if is_known(tags) else [])
        if eligible:
            note = (f"selected (predicted): highest tag on {source['value']['url']} matching semver "
                    f"{semver!r}; Flux's applied revision is running.kustomizations[*].last_applied_revision")
            desired["predicted_release_tag"] = known(eligible[-1], "live-api", f"{tags['evidence']} | {note}",
                                                     tags["observed_at"])
            desired["predicted_release_tag_sha"] = known(tags["value"][eligible[-1]], "live-api",
                                                         tags["evidence"], tags["observed_at"])
            if len(eligible) > 1:
                desired["previous_release_tag"] = known(eligible[-2], "live-api", tags["evidence"],
                                                        tags["observed_at"])
            else:
                desired["previous_release_tag"] = unknown("no earlier eligible tag", "live-api",
                                                          tags["evidence"], tags["observed_at"])
        else:
            desired["predicted_release_tag"] = (
                unknown(f"no tag matches {semver!r}", "live-api", tags["evidence"], tags["observed_at"])
                if is_known(tags) else _carry(tags, "live-api"))
    else:
        desired["predicted_release_tag"] = _carry(source, "artifact",
                                                  None if not is_known(source) else "flux source is not a semver ref")

    declared = None
    if is_known(desired.get("predicted_release_tag")):
        tag = desired["predicted_release_tag"]["value"]
        tree, at = _tag_tree_fact(probe, "vuoro-cloud.tag", repo, tag, tags)
        desired["predicted_release_tag_tree_current"] = tree
        if is_known(tree):
            ref = f"refs/tags/{tag}"
            composition = probe.cloud_app_workloads(
                "vuoro-cloud.composed-app-workloads", repo, desired["predicted_release_tag_sha"]["value"])
            declared_fact = from_probe(composition, "artifact", _read_composed_workloads)
            if is_known(declared_fact):
                declared = declared_fact["value"]
                desired["deployments"] = known(
                    declared["deployments"], "artifact", declared_fact["evidence"], at)
            else:
                desired["deployments"] = declared_fact
            compat = git(probe, "vuoro-cloud.compat", repo, "show", f"{ref}:config/compatibility.json")
            desired["compatibility"] = from_probe(compat, "artifact", lambda r: json.loads(r["stdout"]))
            mirror = git(probe, "vuoro-cloud.compat-mirror", repo, "show",
                         f"{ref}:apps/runtime-config/compatibility.json")
            mirror_fact = from_probe(mirror, "artifact", lambda r: json.loads(r["stdout"]))
            restamp(desired, ["compatibility"], at)
            if is_known(desired["compatibility"]):
                comp = desired["compatibility"]["value"]
                desired["release_ready"] = known(comp.get("release_ready"), "artifact",
                                                 desired["compatibility"]["evidence"], at)
                desired["compatibility_mirror_agrees"] = (
                    known(mirror_fact["value"].get("packages", {}).get("vuoro-service")
                          == comp.get("packages", {}).get("vuoro-service"), "artifact",
                          f"{tag}: config/compatibility.json vs apps/runtime-config/compatibility.json "
                          "packages.vuoro-service (the non-secret half of verify-runtime-pin.py)", at)
                    if is_known(mirror_fact) else _carry(mirror_fact, "artifact"))
        else:
            for name in ("deployments", "compatibility", "release_ready"):
                desired[name] = _carry(tree, "derived")
        previous_tag = desired.get("previous_release_tag", {})
        if is_known(previous_tag) and is_known(desired.get("compatibility")):
            ptree, pat = _tag_tree_fact(probe, "vuoro-cloud.previous-tag", repo, previous_tag["value"], tags)
            if is_known(ptree):
                prev = git(probe, "vuoro-cloud.compat-previous", repo, "show",
                           f"refs/tags/{previous_tag['value']}:config/compatibility.json")
                previous = from_probe(prev, "artifact", lambda r: json.loads(r["stdout"]))
                restamp({"p": previous}, ["p"], pat)
            else:
                previous = ptree
        else:
            previous = _carry(previous_tag if not is_known(previous_tag) else desired.get("compatibility"),
                              "artifact")
        desired["previous_compatibility"] = previous
        if is_known(previous) and is_known(desired.get("compatibility")):
            desired["compatibility_discriminates"] = known(
                any(previous["value"].get(k) != desired["compatibility"]["value"].get(k) for k in _COMPAT_KEYS),
                "derived", f"{previous_tag['value']} vs {tag} over {list(_COMPAT_KEYS)}: when equal, matching "
                "served compatibility cannot tell which tag is applied", None)
            desired["release_report_card"] = _run_report_card(
                probe, repo, tag, previous_tag["value"], previous["value"], desired["compatibility"]["value"])
        else:
            desired["release_report_card"] = unknown(
                "the report card needs both the newest and the previous release compatibility; "
                f"previous: {(previous or {}).get('reason') or 'unknown'}", "derived", "build_report_card")
    # running: cluster (tunnel-gated) + what the control plane serves publicly
    tunnel = probe.run("vuoro-cloud.tunnel", ["ip", "-br", "link", "show", cfg["tunnel_interface"]], timeout=10)
    if tunnel.get("ok"):
        running = running_workloads(probe, "vuoro-cloud", cfg["kubeconfig"], cfg["namespace"],
                                    cfg["kustomizations"])
    else:
        reason = (f"operator tunnel {cfg['tunnel_interface']} is down; the PoC API is reachable only "
                  "through it (nmcli connection up vuoro-cloud-operator), and a read-only report "
                  "does not bring tunnels up")
        running = {name: unknown(reason, "cluster", tunnel.get("evidence", "ip link"), tunnel.get("observed_at"))
                   for name in ("deployments", "pod_images", "cronjobs", "jobs", "kustomizations")}
    manifest = probe.http("vuoro-cloud.bootstrap-manifest", cfg["api"] + "/api/control/v1/bootstrap/manifest")
    running["served_compatibility"] = from_probe(manifest, "live-api", _json_out)

    usable: dict[str, Any] = {}
    disco = probe.http("vuoro-cloud.discovery", cfg["api"] + "/.well-known/vuoro")
    usable["discovery"] = from_probe(disco, "live-api", lambda r: {
        k: _json_out(r).get(k) for k in ("environment_id", "api_endpoint", "client_protocol")})
    workspace_token, workspace_reason = (None, None) if probe.replay else _workspace_credential(cfg["profile"])
    usable["handshake"] = _cloud_handshake_fact(probe, cfg["profile"], cfg["api"],
                                                workspace_token, workspace_reason)
    if probe.replay:
        catalog = probe.http("vuoro-cloud.catalog", cfg["api"] + "/api/catalog/v1")
        usable["catalog"] = from_probe(catalog, "live-api", lambda r: _catalog_summary(_json_out(r), r))
    else:
        if workspace_reason:
            usable["catalog"] = unknown(workspace_reason, "live-api", f"GET {cfg['api']}/api/catalog/v1")
        else:
            catalog = probe.http(
                "vuoro-cloud.catalog", cfg["api"] + "/api/catalog/v1",
                headers={PROTOCOL_HEADER: str(CLIENT_PROTOCOL), "User-Agent": VUORO_CLOUD_USER_AGENT},
                secret_headers={"Authorization": f"Bearer {workspace_token}"}, transform=_minimize_catalog)
            usable["catalog"] = from_probe(catalog, "live-api",
                                           lambda r: _catalog_summary(_json_out(r), r))
    token_file = cfg["operator_token_file"]
    token, token_reason = (None, None) if probe.replay else _read_credential(token_file, "operator credential")
    if probe.replay or token:
        rollout = probe.http("vuoro-cloud.rollout-status", cfg["api"] + "/api/control/v1/operator/rollout/status",
                             secret_headers={"Authorization": f"Bearer {token}"} if token else None)
        usable["fleet_rollout"] = from_probe(rollout, "live-api", _json_out)
    else:
        usable["fleet_rollout"] = unknown(token_reason or "operator credential is unavailable", "live-api",
                                          f"GET {cfg['api']}/api/control/v1/operator/rollout/status")
    token = None

    held = held_from_running(running, declared)
    fleet = usable["fleet_rollout"]
    absent_maintenance = (
        "rollout/status carries no `maintenance_workspaces` field yet (requested from the vuoro-cloud "
        "lane, docs/runbooks/estate-status.md); per-workspace routes need membership and the "
        "workspaces table is reachable only through an audited database path")
    held["tenants_in_maintenance"] = _rollout_field(
        fleet, "maintenance_workspaces",
        _maintenance_labels, absent_maintenance)
    document = {"held_workspace_allowlist": held_workspace_allowlist(
        probe, agentops_main or unknown("agentops remote main not observed", "live-api", "git ls-remote"))}
    held["tenant_hold_review"] = _tenant_hold_review(
        _rollout_field(fleet, "maintenance_workspaces", lambda v: v, absent_maintenance),
        document["held_workspace_allowlist"])
    configured_pin, actual_pin = _tenant_runtime_pin_facts(fleet)
    running["tenant_runtime_pin_configured"] = configured_pin
    controller_pin = _observe_controller_pin(probe, cfg["kubeconfig"], cfg["namespace"], running)
    if is_known(controller_pin):
        actual_pin = controller_pin
    else:
        actual_pin["reason"] += "; " + controller_pin["reason"]
    running["tenant_runtime_pin"] = actual_pin
    env = {"id": "vuoro-cloud", "kind": "cluster", "desired": desired, "running": running,
           "usable": usable, "held": held, "document": document, "receipts": {}}
    env["gate"] = derive_vuoro_cloud_gate(env)
    profile_valid = False
    try:
        validator_path = ROOT / "scripts/validate_vuoro_profiles.py"
        spec = importlib.util.spec_from_file_location("validate_vuoro_profiles", validator_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load profile validator at {validator_path}")
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)
        workstation = validator.validate_environment(ROOT / "environment-record/workstation-linux.vuoro-shared.json")
        validator.validate_profile(ROOT / "environment-record/profiles/workstation-vuoro-cloud.json", workstation)
        profile_valid = True
    except (ImportError, OSError, ValueError):
        pass
    self_use_record = _load_operator_self_use_record()
    self_use_record["profile_valid"] = profile_valid
    compat = desired.get("compatibility", {})
    pinned_pair = None
    if is_known(compat):
        packages = compat["value"].get("packages", {})
        pinned_pair = {"tenant_runtime_pin": packages.get("vuoro-service"),
                       "sprintctl_version": packages.get("sprintctl")}
    env["operator_self_use"] = evaluate_operator_self_use(
        self_use_record, desired_release_ready=desired.get("release_ready"),
        today=probe.observation_date(), pinned_pair=pinned_pair)
    return env


OPERATOR_SELF_USE_RECORD = ROOT / "environment-record/vuoro-cloud.operator-self-use.json"
OPERATOR_SCOPE = {"environment_id": "vuoro-cloud", "workspace_id": "01M3ABJS1QW0Q6BNDCHP0DDTYF",
                  "workspaces": ["kotona"], "operator_owned": True, "host_owner": "operator"}


def _valid_iso_date(value):
    try: datetime.strptime(value, "%Y-%m-%d")
    except (TypeError, ValueError): return False
    return True


def _load_operator_self_use_record() -> dict[str, Any]:
    import hashlib
    # Load by path: this file runs both as `scripts.estate_status` (tests) and as a
    # plain script (`agentops estate status`), where `scripts` is not importable.
    _spec = importlib.util.spec_from_file_location("_agentops_schema_check", Path(__file__).resolve().with_name("schema_check.py"))
    schema_check = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(schema_check)
    try:
        raw = OPERATOR_SELF_USE_RECORD.read_bytes()
        value = json.loads(raw)
        schema = json.loads((ROOT / "environment-record/vuoro-cloud-operator-self-use.schema.json").read_text())
        errors = schema_check.validate(value, schema)
        if isinstance(value, dict) and not errors:
            if not _valid_iso_date(value.get("reviewed_on")) or not _valid_iso_date(value.get("pat", {}).get("expires_on")):
                return {"_record_error": "record has a missing or invalid ISO date", "_record_sha256": hashlib.sha256(raw).hexdigest()}
            value["_record_sha256"] = hashlib.sha256(raw).hexdigest()
            return value
        value_hash = hashlib.sha256(raw).hexdigest() if "raw" in locals() else hashlib.sha256(b"").hexdigest()
        if isinstance(value, dict):
            scope = value.get("scope") if isinstance(value.get("scope"), dict) else {}
            pat = value.get("pat") if isinstance(value.get("pat"), dict) else {}
            if (scope != OPERATOR_SCOPE or pat.get("workspace") != "kotona"
                    or pat.get("authorities") != ["work:read"]
                    or value.get("fallback_environment") not in (None, "vuoro-shared")
                    or value.get("vuoro_shared_fallback") is False):
                value["_record_sha256"] = value_hash
                return value
        return {"_record_error": "record does not match schema: " + "; ".join(errors), "_record_sha256": value_hash}
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return {"_record_error": "record missing" if not OPERATOR_SELF_USE_RECORD.exists() else f"record unreadable: {exc}",
                "_record_sha256": hashlib.sha256(raw).hexdigest() if "raw" in locals() else None}


def evaluate_operator_self_use(record: dict[str, Any], *, desired_release_ready: dict[str, Any] | None,
                               today: Any, pinned_pair: dict[str, Any] | None = None) -> dict[str, Any]:
    """Evaluate the deliberately narrow operator-owned workspace qualification."""
    import datetime as _datetime
    def parsed(value):
        try:
            if not isinstance(value, str) or not value: return None
            return _datetime.date.fromisoformat(value)
        except (TypeError, ValueError): return None
    today = parsed(str(today)) if not isinstance(today, _datetime.date) else today
    today = today or _datetime.date.today()
    record = record if isinstance(record, dict) else {}
    record.setdefault("_record_sha256", __import__("hashlib").sha256(json.dumps(record, sort_keys=True, default=str).encode()).hexdigest())
    if record.get("_record_error"):
        reason = record["_record_error"]
        return _self_use_result("not_met", None, reason, None, None, record.get("_record_sha256"), desired_release_ready)
    # Scope and authority drift is void by design, even if the edited record no
    # longer passes the record schema.
    scope = record.get("scope") if isinstance(record.get("scope"), dict) else {}
    pat = record.get("pat") if isinstance(record.get("pat"), dict) else {}
    if (scope != OPERATOR_SCOPE):
        return _self_use_result("void", None, "record scope differs from fixed kotona scope", None, "record scope differs from fixed kotona scope", record.get("_record_sha256"), desired_release_ready)
    if pat.get("workspace") != "kotona" or pat.get("authorities") != ["work:read"]:
        return _self_use_result("void", None, "PAT workspace or authority scope changed", None, "PAT workspace or authority scope changed", record.get("_record_sha256"), desired_release_ready)
    if record.get("fallback_environment") not in (None, "vuoro-shared") or record.get("vuoro_shared_fallback") is False:
        return _self_use_result("void", None, "vuoro-shared removed or demoted as fallback", None, "vuoro-shared removed or demoted as fallback", record.get("_record_sha256"), desired_release_ready)
    if record.get("revoked") or record.get("pat_reissued") or record.get("tenant_runtime_pin_changed_after_composition"):
        reason = "record marked revoked" if record.get("revoked") else "PAT reissued without record update" if record.get("pat_reissued") else "tenant runtime or Sprintctl pin changed after composition qualification"
        return _self_use_result("void", None, reason, None, reason, record.get("_record_sha256"), desired_release_ready)
    refs = record.get("evidence_refs") if isinstance(record.get("evidence_refs"), dict) else {}
    composition = refs.get("composition_qualification") if isinstance(refs.get("composition_qualification"), dict) else {}
    plan_path, plan_error = _bound_evidence_path(refs.get("cutover_plan"), refs.get("cutover_plan_sha256"))
    comp_path, comp_error = _bound_evidence_path(composition.get("ref"), composition.get("sha256"))
    obs_path, obs_error = _bound_evidence_path(refs.get("restored_observation"), refs.get("restored_observation_sha256"))
    rehearsal_path, rehearsal_error = _bound_evidence_path(refs.get("cutover_rehearsal"), refs.get("cutover_rehearsal_sha256"))
    plan_rows = _cutover_rows_path(plan_path)
    comp_doc = _read_json_evidence(comp_path)
    comp_pins = comp_doc.get("pinned_pair", comp_doc.get("pins", {})) if isinstance(comp_doc, dict) else {}
    composition_matches = (not comp_error and comp_doc is not None and isinstance(pinned_pair, dict)
                           and all(pinned_pair.get(k) for k in ("tenant_runtime_pin", "sprintctl_version"))
                           and composition.get("pinned_pair") == pinned_pair and isinstance(comp_pins, dict) and comp_pins == pinned_pair)
    expiry = pat.get("expires_on", "")
    reviewed = parsed(record.get("reviewed_on"))
    expiry_date = parsed(expiry)
    obs_doc = _read_json_evidence(obs_path)
    observation = obs_doc if isinstance(obs_doc, dict) and obs_doc.get("status") == "restored" and parsed(obs_doc.get("date")) else None
    rehearsal_doc = _read_json_evidence(rehearsal_path)
    rehearsal_date = parsed(rehearsal_doc.get("date")) if isinstance(rehearsal_doc, dict) else None
    obs_date = parsed(observation.get("date")) if observation else None
    void = None
    if record.get("revoked"):
        void = "record marked revoked"
    elif not expiry_date:
        void = "PAT expiry date is missing or invalid"
    elif today >= expiry_date:
        void = "PAT is past expiry"
    elif record.get("pat_reissued"):
        void = "PAT reissued without record update"
    elif isinstance(desired_release_ready, dict) and desired_release_ready.get("status") == "known" and desired_release_ready.get("value") is True:
        void = "release_ready is true"
    elif not reviewed:
        void = "reviewed_on date is missing or invalid"
    elif reviewed > today:
        void = "reviewed_on is in the future"
    elif (today - reviewed).days >= 90:
        void = "reviewed_on is at least 90 days old"
    elif (record.get("tenant_runtime_pin_changed_after_composition") or
          (isinstance(composition, dict) and pinned_pair and all(pinned_pair.get(k) for k in ("tenant_runtime_pin", "sprintctl_version")) and composition.get("pinned_pair")
           and composition.get("pinned_pair") != pinned_pair)):
        void = "tenant runtime or Sprintctl pin changed after composition qualification"
    elif record.get("vuoro_shared_fallback") is False or record.get("fallback_environment") not in (None, "vuoro-shared"):
        void = "vuoro-shared removed or demoted as fallback"
    elif not observation and _no_restored_observation_age(refs, today):
        void = "no restored observation for at least 30 days"
    elif rehearsal_date and observation and rehearsal_date > obs_date:
        void = "a rehearsal is newer than the latest restored observation"
    elif observation and (today - obs_date).days >= 30:
        void = "restored observation is at least 30 days old"

    checks = [
        (record.get("profile_valid") is True, "B1 workstation vuoro.cloud profile does not pass validation"),
        (plan_rows is not None and plan_rows == [], "B2 cutover plan has open in-scope rows"),
        (composition_matches,
         "B3 composition qualification receipt is absent for the pinned pair"),
        (observation is not None and rehearsal_date is not None and obs_date > rehearsal_date, "B4 restored backup observation after cutover rehearsal is absent"),
        (expiry_date is not None and reviewed is not None and expiry_date >= today and (expiry_date - reviewed).days <= 30, "B5 PAT expiry is not within 30 days of review"),
        (record.get("vuoro_shared_fallback") is True and record.get("fallback_environment") == "vuoro-shared", "B6 vuoro-shared is not declared as fallback"),
        (isinstance(desired_release_ready, dict) and desired_release_ready.get("status") == "known" and desired_release_ready.get("value") is False, "B7 release_ready is not known false"),
    ]
    # Digest and malformed-evidence failures have specific reasons. B2 is
    # evaluated first so the checked-in real record remains explicitly blocked there.
    digest_errors = [e for e in (plan_error, comp_error, obs_error, rehearsal_error) if e]
    evidence_errors = []
    for label, doc, path, error in (("composition receipt", comp_doc, comp_path, comp_error), ("restored observation", obs_doc, obs_path, obs_error), ("rehearsal", rehearsal_doc, rehearsal_path, rehearsal_error)):
        if path is not None and doc is None: evidence_errors.append(f"{label} is malformed or unreadable")
        elif error: evidence_errors.append(error)
    if plan_path is not None and plan_rows is None: evidence_errors.append("cutover plan must contain exactly one valid open-rows marker block")
    if isinstance(pinned_pair, dict) and any(not pinned_pair.get(k) for k in ("tenant_runtime_pin", "sprintctl_version")):
        evidence_errors.append("live pair unknown")
    if obs_date and obs_date > today: evidence_errors.append("restored observation date is in the future")
    if rehearsal_date and rehearsal_date > today: evidence_errors.append("rehearsal date is in the future")
    if obs_date and reviewed and obs_date > reviewed: evidence_errors.append("restored observation date is after reviewed_on")
    if rehearsal_date and reviewed and rehearsal_date > reviewed: evidence_errors.append("rehearsal date is after reviewed_on")
    status = "void" if void else "not_met" if (digest_errors or evidence_errors or not all(ok for ok, _ in checks)) else "met"
    first_failure = ("B2 cutover plan has open in-scope rows" if plan_rows not in ([], None) else None)
    first_failure = first_failure or next(iter(evidence_errors), None) or next(iter(digest_errors), None) or next((m for ok, m in checks if not ok), None)
    expiry_candidates = [d for d in (expiry_date, reviewed + _datetime.timedelta(days=90) if reviewed else None,
                                     parsed(observation["date"]) + _datetime.timedelta(days=30) if observation else None) if d]
    expires_date = min(expiry_candidates) if expiry_candidates else None
    expires = expires_date.isoformat() if expires_date else None
    if status == "void":
        release_value = desired_release_ready.get("value") if isinstance(desired_release_ready, dict) else None
        label = f"operator-self-use: void (release_ready={json.dumps(release_value)}; {void}). NOT release_ready."
    elif status == "not_met":
        release_value = desired_release_ready.get("value") if isinstance(desired_release_ready, dict) and desired_release_ready.get("status") == "known" else "unknown"
        rendered_release = json.dumps(release_value) if release_value != "unknown" else "unknown"
        label = f"operator-self-use: not_met ({first_failure}). NOT release_ready. release_ready={rendered_release}."
    else:
        governs = "PAT expiry" if expires_date == expiry_date else "review age" if reviewed and expires_date == reviewed + _datetime.timedelta(days=90) else "restored observation age"
        label = f"operator-self-use: met. NOT release_ready. Valid only for operator-owned workspace(s) kotona; grants nothing to other users, tenants or hosts. release_ready=false. Expires {expires} ({governs})."
    return {"status": status, "not_release_ready": True, "scope": OPERATOR_SCOPE,
            "record_sha256": record["_record_sha256"],
            "expires_on": expires, "label": label, **({"first_failing_check": first_failure} if first_failure else {}),
            **({"void_reason": void} if void else {})}


def _evidence_path(ref):
    if not isinstance(ref, str) or not ref: return None
    path = (ROOT / ref).resolve()
    try: path.relative_to(ROOT.resolve())
    except ValueError: return None
    return path if path.is_file() else None


def _read_json_evidence(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path else None
        return value if isinstance(value, dict) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError): return None


def _cutover_rows_path(path):
    if not path: return None
    import re
    try:
        raw = path.read_text(encoding="utf-8")
        # Fail closed: the token must occur exactly once anywhere in the raw
        # file, so fence/quote parsing can never hide a second marker.
        if raw.count("operator-self-use-open-rows:v1") != 1: return None
        lines = raw.splitlines(keepends=True)
        hidden = []
        fence = None
        for line in lines:
            stripped = line.lstrip()
            if fence:
                hidden.append(True)
                if re.match(rf"^{re.escape(fence[0])}{{{len(fence)},}}\s*$", stripped): fence = None
                continue
            opening = re.match(r"^(`{3,}|~{3,})", stripped)
            if opening:
                fence = opening.group(1)
                hidden.append(True)
                continue
            hidden.append(bool(re.match(r"^>\s?", stripped)))
        match = re.search(r"<!--\s*operator-self-use-open-rows:v1\s*(.*?)\s*-->", raw, re.S)
        if not match: return None
        # Every line the comment spans must be visible: a fence or quote line
        # inside the body would otherwise be dropped from what is parsed.
        offsets, position = [], 0
        for line in lines:
            offsets.append((position, position + len(line)))
            position += len(line)
        for (start, end), is_hidden in zip(offsets, hidden):
            if is_hidden and start < match.end() and end > match.start(): return None
        value = json.loads(match.group(1))
        return value if isinstance(value, list) and all(isinstance(item, str) for item in value) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError): return None


def _no_restored_observation_age(refs, today):
    if not isinstance(refs, dict): return False
    path, error = _bound_evidence_path(refs.get("restored_observation"), refs.get("restored_observation_sha256"))
    if error: return False
    doc = _read_json_evidence(path)
    day = doc.get("date") if isinstance(doc, dict) and doc.get("status") != "restored" else None
    return bool(_valid_iso_date(day) and (today - datetime.strptime(day, "%Y-%m-%d").date()).days >= 30)


def _bound_evidence_path(ref, expected):
    import hashlib
    if not isinstance(ref, str) or not ref:
        return None, "evidence reference is missing or not a string"
    if "\x00" in ref:
        return None, "evidence path is invalid"
    if Path(ref).is_absolute() or ".." in Path(ref).parts:
        return None, "evidence path is invalid"
    path = _evidence_path(ref)
    if path is None: return None, "evidence file is missing or outside the repository"
    try: actual = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError: return None, "evidence file is unreadable"
    if not isinstance(expected, str) or actual != expected: return path, f"{Path(ref).name} digest mismatch"
    return path, None


def _self_use_result(status, expires, reason, first_failure, void, record_sha256=None, desired_release_ready=None):
    release_value = desired_release_ready.get("value") if isinstance(desired_release_ready, dict) and desired_release_ready.get("status") == "known" else "unknown"
    rendered_release = json.dumps(release_value) if release_value != "unknown" else "unknown"
    label = f"operator-self-use: {status} (release_ready={rendered_release}; {reason}). NOT release_ready."
    out = {"status": status, "not_release_ready": True, "scope": OPERATOR_SCOPE,
           "label": label, "record_sha256": record_sha256}
    if expires is not None: out["expires_on"] = expires
    if first_failure: out["first_failing_check"] = first_failure
    if void: out["void_reason"] = void
    return out


CONFIGURED_RUNTIME_PIN_SOURCE = "compatibility-manifest:packages.vuoro-service"
LEGACY_RUNTIME_PIN_SOURCE = "VUORO_CLOUD_RUNTIME_IMAGE"


def _runtime_pin_configuration(value: Any) -> dict[str, str]:
    """Validate only the two known reader-configuration wire contracts.

    Neither response is a controller heartbeat or an applied runtime image.
    A new owner observation type must be reviewed explicitly, not inferred
    from a caller-supplied source string or extra fields.
    """
    if not isinstance(value, dict) or set(value) != {"digest", "source"}:
        raise ValueError("runtime_image must contain exactly digest and source")
    digest, pin_source = value["digest"], value["source"]
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("runtime_image digest is not a complete sha256 digest")
    if pin_source not in (CONFIGURED_RUNTIME_PIN_SOURCE, LEGACY_RUNTIME_PIN_SOURCE):
        raise ValueError("runtime_image has an unreviewed source")
    return {"digest": digest, "source": pin_source}


def _controller_pin_receipt(logs: str) -> str:
    """Only a unique, exact controller pin receipt paired with its manifest receipt."""
    schemas = ("vuoro-controller-runtime-pin-loaded/v1", "vuoro-controller-manifest-loaded/v1")
    rows: dict[str, list[dict]] = {schema: [] for schema in schemas}
    for line in logs.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("schema_version"), str) and row["schema_version"] in rows:
            rows[row["schema_version"]].append(row)
    if any(len(values) != 1 for values in rows.values()):
        raise ValueError("missing or duplicate controller startup receipt")
    pin, manifest = (rows[schema][0] for schema in schemas)
    if set(pin) != {"schema_version", "digest", "manifest_sha256"} or set(manifest) != {
        "schema_version", "manifest_sha256", "tenant_schema_preferred"
    } or not all(isinstance(pin[k], str) and DIGEST.fullmatch(pin[k]) for k in ("digest", "manifest_sha256")) or (
        manifest["manifest_sha256"] != pin["manifest_sha256"]
        or type(manifest["tenant_schema_preferred"]) is not int or manifest["tenant_schema_preferred"] <= 0
    ):
        raise ValueError("invalid controller startup receipt")
    return pin["digest"]


def _controller_identity(raw: dict[str, Any], pod: str) -> tuple:
    meta, status = raw["metadata"], raw["status"]
    owners = meta.get("ownerReferences", [])
    containers = [c for c in status.get("containerStatuses", []) if c.get("name") == "controller"]
    if (meta.get("name") != pod or meta.get("deletionTimestamp") or
        meta.get("labels", {}).get("app.kubernetes.io/name") != "vuoro-tenant-controller" or
        len(owners) != 1 or owners[0].get("kind") != "ReplicaSet" or
        not owners[0].get("controller") or not owners[0].get("uid") or
        status.get("phase") != "Running" or len(containers) != 1):
        raise ValueError("not a live controller pod")
    c = containers[0]
    if (not meta.get("uid") or not c.get("ready") or not c.get("containerID") or
        not digest_of(c.get("imageID")) or type(c.get("restartCount")) is not int or
        not c.get("state", {}).get("running", {}).get("startedAt")):
        raise ValueError("controller container identity unavailable")
    return (meta["uid"], owners[0]["uid"], c["containerID"], c["imageID"],
            c["restartCount"], c["state"]["running"]["startedAt"])


def _observe_controller_pin(probe: Probe, kubeconfig: Path, namespace: str,
                            running: dict[str, Any]) -> dict:
    pods = running.get("pod_images")
    if not is_known(pods):
        return unknown("controller pods unavailable", "cluster", "controller startup pin")
    candidates = [p["pod"] for p in pods["value"] if p.get("container") == "controller"
                  and p.get("ready") and p.get("phase") == "Running"]
    if len(candidates) != 1:
        return unknown("expected one ready controller pod", "cluster", "controller startup pin")
    pod = candidates[0]
    before = kget(probe, "vuoro-cloud.controller-pin-before", kubeconfig, "pod", namespace, (pod,))
    identity = from_probe(before, "cluster", lambda r: _controller_identity(_json_out(r), pod))
    if not is_known(identity):
        return identity
    receipt = probe.cloud_controller_pin_receipt("vuoro-cloud.controller-pin-receipt", kubeconfig, namespace, pod)
    actual = from_probe(receipt, "cluster", _json_out)
    if not is_known(actual):
        return actual
    if not isinstance(actual["value"], str) or not DIGEST.fullmatch(actual["value"]):
        return unknown("invalid controller runtime digest", "cluster", actual["evidence"])
    after = kget(probe, "vuoro-cloud.controller-pin-after", kubeconfig, "pod", namespace, (pod,))
    again = from_probe(after, "cluster", lambda r: _controller_identity(_json_out(r), pod))
    if not is_known(again) or again["value"] != identity["value"]:
        return unknown("controller pod/container changed during observation", "cluster", actual["evidence"])
    return known(actual["value"], "cluster", f"{actual['evidence']} | stable pod/container identity before and after",
                 actual["observed_at"])


def _tenant_runtime_pin_facts(fleet: dict[str, Any]) -> tuple[dict, dict]:
    # Preserve only what the authenticated reader actually says. Earlier
    # releases emitted their own environment value; the new reader emits
    # its mounted default manifest pin. Neither speaks for the controller
    # process's consumed snapshot, even when all declared digests agree.
    if not is_known(fleet):
        configured = _carry(fleet, "live-api")
    elif not isinstance(fleet["value"], dict) or fleet["value"].get("schema_version") != "vuoro-rollout-status/v1":
        configured = unknown("rollout/status runtime_image schema is malformed or unreviewed",
                             "live-api", fleet["evidence"], fleet["observed_at"])
    elif fleet["value"].get("runtime_image") is None:
        configured = unknown("rollout/status has no runtime_image observation; legacy SOPS values are not decrypted",
                             "live-api", fleet["evidence"], fleet["observed_at"])
    else:
        configured = _rollout_field(fleet, "runtime_image", _runtime_pin_configuration,
                                    "rollout/status has no runtime_image observation")

    if is_known(configured):
        label = configured["value"]["source"]
        scope = ("reader's mounted default compatibility manifest" if label == CONFIGURED_RUNTIME_PIN_SOURCE
                 else "legacy serving process's own environment")
        reason = f"runtime_image describes the {scope}, not the controller's consumed pin; no controller-load observation"
    else:
        reason = "actual controller-consumed pin has no owner observation; " + configured["reason"]
    actual = unknown(reason, "live-api", configured["evidence"], configured["observed_at"])
    return configured, actual


def _maintenance_labels(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise TypeError("maintenance_workspaces is not a list")
    return [_maintenance_label(w) for w in value]


def _maintenance_label(w: dict[str, Any]) -> str:
    """Workspace id plus the hold columns rollout/status already serves (state, maintenance_mode,
    since), so the gate detail says why a workspace is held. The route serves no slug or reason."""
    if not isinstance(w, dict) or not isinstance(w.get("id"), str) or not w["id"]:
        raise TypeError(f"maintenance entry is not an object with a string id: {w!r}"[:200])
    extra = ", ".join(f"{k}={w[k]}" for k in ("state", "maintenance_mode", "since") if w.get(k) is not None)
    return f"{w['id']} ({extra})" if extra else w["id"]


# Reviewed allowlist of vuoro-cloud workspaces held in maintenance by design. It is read
# from agentops origin/main (merged, reviewed content only), never from the working tree.
HELD_ALLOWLIST_REL = "environment-record/vuoro-cloud.held-workspaces.json"
HELD_ALLOWLIST_SCHEMA = "vuoro-cloud-held-workspaces/v1"
_ULID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_ALLOWLIST_KEYS = {"workspace_id", "slug", "reason", "reviewer", "reviewed_on", "expected_state",
                   "expected_maintenance_mode", "expected_read_only", "retire_blocked_by", "note"}


def parse_held_allowlist(text: str) -> dict[str, dict[str, Any]]:
    """Allowlist entries keyed by workspace id. Strict: any defect rejects the whole list,
    so a malformed list exempts nothing (fail closed to `holds`)."""
    doc = json.loads(text)
    if not isinstance(doc, dict) or doc.get("schema_version") != HELD_ALLOWLIST_SCHEMA \
            or doc.get("environment_id") != "vuoro-cloud" or not isinstance(doc.get("entries"), list):
        raise ValueError(f"not a {HELD_ALLOWLIST_SCHEMA} document for vuoro-cloud")
    out: dict[str, dict[str, Any]] = {}
    for i, e in enumerate(doc["entries"]):
        where = f"entries[{i}]"
        if not isinstance(e, dict):
            raise ValueError(f"{where} is not an object")
        wid = e.get("workspace_id")
        if not isinstance(wid, str) or not _ULID.fullmatch(wid):
            raise ValueError(f"{where}.workspace_id is not a workspace ULID")
        if wid in out:
            raise ValueError(f"{where}.workspace_id {wid} is listed twice")
        unknown_keys = set(e) - _ALLOWLIST_KEYS
        if unknown_keys:
            raise ValueError(f"{where} has unknown keys {sorted(unknown_keys)}")
        if e.get("expected_state") != "READY":
            raise ValueError(f"{where}.expected_state must be READY")
        for key in ("slug", "reason", "reviewer"):
            if not isinstance(e.get(key), str) or not e[key].strip():
                raise ValueError(f"{where}.{key} must be a non-empty string")
        if not isinstance(e.get("reviewed_on"), str) or not _DAY.fullmatch(e["reviewed_on"]):
            raise ValueError(f"{where}.reviewed_on must be YYYY-MM-DD")
        if e.get("expected_maintenance_mode") is not True:
            raise ValueError(f"{where}.expected_maintenance_mode must be true")
        if not isinstance(e.get("expected_read_only"), bool):
            raise ValueError(f"{where}.expected_read_only must be a boolean")
        blocked = e.get("retire_blocked_by")
        if not isinstance(blocked, list) or not blocked \
                or not all(isinstance(b, str) and b.strip() for b in blocked):
            raise ValueError(f"{where}.retire_blocked_by must be a non-empty list of strings")
        out[wid] = e
    return out


def held_workspace_allowlist(probe: Probe, agentops_main: dict[str, Any]) -> dict[str, Any]:
    """The allowlist at agentops origin/main, known only while that local ref equals the remote
    main: an entry removed upstream must not keep exempting a hold from a stale clone."""
    evidence = f"git:agentops@origin/main:{HELD_ALLOWLIST_REL}"
    local, current, at = ref_current(probe, "vuoro-cloud.agentops-main", ROOT, "origin/main", agentops_main)
    if not is_known(current) or not current["value"]:
        why = current.get("reason") if not is_known(current) else (
            f"local origin/main is behind the remote ({current['evidence']}); rerun with --fetch")
        return unknown(f"held-workspace allowlist not read: {why}", "document", evidence, at)
    shown = git(probe, "vuoro-cloud.held-allowlist", ROOT, "show", f"{local['value']}:{HELD_ALLOWLIST_REL}")
    fact = from_probe(shown, "document", lambda r: parse_held_allowlist(r["stdout"]))
    fact["evidence"] = f"git:agentops@origin/main({_short(local['value'])}):{HELD_ALLOWLIST_REL}"
    return fact


def _allowlist_deviation(w: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    """Why a served maintenance entry does not match its recorded expectation (empty: matches)."""
    why = []
    if w.get("state") != entry["expected_state"]:
        why.append(f"state={w.get('state')!r}, expected {entry['expected_state']!r}")
    if w.get("maintenance_mode") is not True:
        why.append(f"maintenance_mode={w.get('maintenance_mode')!r}, expected True")
    if "read_only" in w and w["read_only"] is not entry["expected_read_only"]:
        why.append(f"read_only={w['read_only']!r}, expected {entry['expected_read_only']!r}")
    if w.get("active_migration_id") is not None:
        why.append(f"active_migration_id={w['active_migration_id']!r}")
    return why


def classify_tenant_holds(workspaces: Any, allowlist: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    """Split served `maintenance_workspaces` into holds that block and reviewed holds by design.

    An entry is held-by-design only when its id is allowlisted AND the served fields match the
    recorded expectation AND no migration is active. Everything else blocks, including an
    allowlisted id whose fields deviate. Allowlisted ids no longer served are `allowlist_stale`."""
    if not isinstance(workspaces, list):
        raise TypeError("maintenance_workspaces is not a list")
    allowlist = allowlist or {}
    review: dict[str, Any] = {"blocking": [], "held_by_design": [], "deviating": [], "allowlist_stale": []}
    served = set()
    for w in workspaces:
        label = _maintenance_label(w)  # raises on a non-object entry or a missing id
        wid = w["id"]
        served.add(wid)
        entry = allowlist.get(wid) if isinstance(wid, str) else None
        if entry is None:
            review["blocking"].append(label)
            continue
        why = _allowlist_deviation(w, entry)
        if why:
            review["blocking"].append(label)
            review["deviating"].append({"id": wid, "slug": entry["slug"], "why": why})
        else:
            review["held_by_design"].append({"id": wid, "slug": entry["slug"], "reason": entry["reason"],
                                             "label": label})
    review["allowlist_stale"] = [{"id": wid, "slug": e["slug"]}
                                 for wid, e in sorted(allowlist.items()) if wid not in served]
    return review


def _tenant_hold_review(workspaces: dict[str, Any], allowlist: dict[str, Any]) -> dict[str, Any]:
    """Derived fact: the served maintenance list judged against the reviewed allowlist. An
    unusable allowlist exempts nothing; its reason is kept in `allowlist_error`."""
    if not is_known(workspaces):
        return _carry(workspaces, "derived")
    evidence = f"{workspaces['evidence']} vs {allowlist.get('evidence')}"
    try:
        review = classify_tenant_holds(workspaces["value"], allowlist["value"] if is_known(allowlist) else None)
    except (KeyError, TypeError, ValueError) as error:
        return unknown(f"rollout/status .maintenance_workspaces is malformed: {error}", "derived", evidence,
                       workspaces["observed_at"])
    review["allowlist_error"] = None if is_known(allowlist) else (allowlist.get("reason") or "not observed")
    return known(review, "derived", evidence, workspaces["observed_at"])


def tenant_hold_notes(h: dict[str, Any]) -> list[str]:
    """Gate-detail lines for reviewed holds; empty when the review is not known."""
    review = h.get("tenant_hold_review")
    if not is_known(review):
        return []
    v = review["value"]
    notes = [f"held-by-design: {e['id']} ({e['slug']}, {e['reason']})" for e in v["held_by_design"]]
    notes += [f"allowlist deviates, blocking: {e['id']} ({e['slug']}): {'; '.join(e['why'])}"
              for e in v["deviating"]]
    if v["allowlist_stale"]:
        notes.append("allowlist_stale: " + ", ".join(f"{e['id']} ({e['slug']})" for e in v["allowlist_stale"])
                     + f" no longer in maintenance_workspaces; prune {HELD_ALLOWLIST_REL}")
    if v.get("allowlist_error"):
        notes.append(f"held-workspace allowlist unusable, nothing exempted: {v['allowlist_error']}")
    return notes


def cloud_holds_check(h: dict[str, Any]) -> tuple[bool | None, str]:
    """`holds_check` over CLOUD_HOLDS, where tenants held by design (reviewed allowlist, served
    fields matching) do not block. Without a consistent review every tenant hold blocks."""
    tim, review = h.get("tenants_in_maintenance"), h.get("tenant_hold_review")
    view = dict(h)
    if is_known(tim) and tim["value"] and is_known(review):
        v = review["value"]
        if len(v["blocking"]) + len(v["held_by_design"]) == len(tim["value"]):
            view["tenants_in_maintenance"] = {**tim, "value": v["blocking"]}
    return holds_check(view, CLOUD_HOLDS)


def _rollout_field(fleet: dict[str, Any], field: str, parse: Callable[[Any], Any],
                   absent: str) -> dict[str, Any]:
    """A field of the operator rollout/status document, known only when the control plane serves it."""
    if not is_known(fleet):
        return _carry(fleet, "live-api")
    if field not in fleet["value"]:
        return unknown(absent, "live-api", fleet["evidence"], fleet["observed_at"])
    try:
        return known(parse(fleet["value"][field]), "live-api", f"{fleet['evidence']} .{field}",
                     fleet["observed_at"])
    except (KeyError, TypeError, ValueError) as error:
        return unknown(f"rollout/status .{field} is malformed: {error}", "live-api", fleet["evidence"],
                       fleet["observed_at"])


CLOUD_HOLDS = ("suspended_kustomizations", "suspended_cronjobs", "scaled_below_declared",
               "tenants_in_maintenance")


def _cloud_applied(d: dict[str, Any], r: dict[str, Any]) -> tuple[bool | None, str]:
    if (why := _need(r.get("kustomizations"), d.get("predicted_release_tag"), d.get("predicted_release_tag_sha"))):
        return None, why
    tag, sha = d["predicted_release_tag"]["value"], d["predicted_release_tag_sha"]["value"]
    stale = {n: v["last_applied_revision"] for n, v in r["kustomizations"]["value"].items()
             if not revision_is(v["last_applied_revision"], tag, sha)}
    return not stale, f"Flux has not applied the predicted tag {tag}: {stale}"


def revision_is(revision: Any, ref_name: str, sha: str | None) -> bool:
    """Whether a Flux revision (``<ref>@sha1:<sha>``, or a bare sha) names exactly this ref
    or commit. Anchored: tag ``v0.1.0-poc.7`` must not match ``v0.1.0-poc.76@sha1:...``."""
    if not isinstance(revision, str) or not revision:
        return False
    name, _, digest = revision.partition("@")
    digest = digest.split(":", 1)[-1] if digest else ""
    if sha and (revision == sha or digest == sha):
        return True
    return bool(digest) and name in (ref_name, f"refs/tags/{ref_name}", f"refs/heads/{ref_name}") \
        and (not sha or digest == sha)


def derive_vuoro_cloud_gate(env: dict[str, Any]) -> dict[str, Any]:
    d, r, u, h = env["desired"], env["running"], env["usable"], env["held"]

    def served_matches():
        if (why := _need(d.get("compatibility"), r.get("served_compatibility"))):
            return None, why
        diff = [k for k in _COMPAT_KEYS
                if d["compatibility"]["value"].get(k) != r["served_compatibility"]["value"].get(k)]
        # A match is necessary, not sufficient: when the previous tag declares the same set
        # (desired.compatibility_discriminates false) it cannot show which tag is applied;
        # flux-applied below decides that.
        return not diff, f"served compatibility differs from {d['predicted_release_tag']['value']} in {diff}"

    def rollout():
        if (why := _need(d.get("deployments"), r.get("deployments"), r.get("pod_images"))):
            return None, why
        want = {n: digest_of(next(iter(v["images"].values()))) for n, v in d["deployments"]["value"].items()}
        have: dict[str, set] = {}
        for pod in r["pod_images"]["value"]:
            for name in want:
                if pod["pod"].startswith(name + "-"):
                    have.setdefault(name, set()).add(pod["image_id"])
        off = {n: sorted(have.get(n, set())) for n, w in want.items() if have.get(n) != {w}}
        return not off, f"pods not on declared digests: {off}"

    def fleet():
        if (why := _need(u.get("fleet_rollout"))):
            return None, why
        return bool(u["fleet_rollout"]["value"].get("converged")), "tenant fleet not converged"

    def mirror():
        if (why := _need(d.get("compatibility_mirror_agrees"))):
            return None, why
        return d["compatibility_mirror_agrees"]["value"], "compatibility mirror disagrees with config/compatibility.json"

    def pin():
        if (why := _need(d.get("compatibility"))):
            return None, why
        want = digest_of(d["compatibility"]["value"].get("packages", {}).get("vuoro-service"))
        if want is None:
            return None, "declared vuoro-service has no digest pin"
        configured = r.get("tenant_runtime_pin_configured")
        if is_known(configured):
            try:
                value = _runtime_pin_configuration(configured["value"])
            except ValueError:
                return None, "configured default runtime pin fact is malformed"
            # Only the new common manifest source is authoritative for the
            # configured default. Its mismatch is a concrete configuration
            # drift; its match cannot establish the actually consumed pin.
            if value["source"] == CONFIGURED_RUNTIME_PIN_SOURCE and value["digest"] != want:
                return False, f"configured default tenant runtime pin {value['digest']} != declared {want} (not an applied-image observation)"
        if (why := _need(r.get("tenant_runtime_pin"))):
            return None, why
        have = r["tenant_runtime_pin"]["value"]
        return have == want, f"tenant runtime pin {have} != declared vuoro-service {want}"

    gate = _gate([("flux-source-current", lambda: current_check(d.get("flux_source_ref_is_remote_main"),
                                                                "Flux source read from the watched remote's main")),
                  ("desired-current", lambda: current_check(d.get("predicted_release_tag_tree_current"),
                                                            "local predicted release tag")),
                  ("served-compatibility", served_matches), ("compatibility-mirror", mirror),
                  ("holds", lambda: cloud_holds_check(h)),
                  ("flux-applied", lambda: _cloud_applied(d, r)), ("image-rollout", rollout),
                  ("fleet-converged", fleet), ("tenant-runtime-pin", pin)],
                 ["desired.flux_source_ref_is_remote_main", "desired.predicted_release_tag_tree_current", "desired.compatibility",
                  "running.served_compatibility", "desired.compatibility_mirror_agrees",
                  *(f"held.{n}" for n in CLOUD_HOLDS), "held.tenant_hold_review", "running.kustomizations",
                  "desired.deployments", "running.pod_images", "usable.fleet_rollout",
                  "running.tenant_runtime_pin_configured", "running.tenant_runtime_pin"],
                 notes=tenant_hold_notes(h), notes_at="holds")
    return {"next_blocking_gate": gate, "recovery_class": derive_vuoro_cloud_recovery(env)}


def derive_vuoro_cloud_recovery(env: dict[str, Any]) -> dict[str, Any]:
    """Cancel while the predicted tag is not applied; once it is, the report card's rollback
    boundary decides. Every input (cluster, holds, fleet, both compatibility sets) must be
    known: a recovery chosen without them would be assumed, not derived."""
    d, r, u, h = env["desired"], env["running"], env["usable"], env["held"]
    required = {
        "desired.predicted_release_tag": d.get("predicted_release_tag"),
        "desired.compatibility": d.get("compatibility"),
        "desired.previous_compatibility": d.get("previous_compatibility"),
        "desired.release_report_card": d.get("release_report_card"),
        "desired.release_ready": d.get("release_ready"),
        "running.kustomizations": r.get("kustomizations"),
        "running.deployments": r.get("deployments"),
        "running.pod_images": r.get("pod_images"),
        **{f"held.{n}": h.get(n) for n in CLOUD_HOLDS},
        "usable.fleet_rollout": u.get("fleet_rollout"),
    }
    evidence = "derived from " + ", ".join(required)
    missing = [name for name, fact in required.items() if not is_known(fact)]
    if missing:
        first = required[missing[0]]
        return unknown(f"unknown input(s) {missing}; first: {(first or {}).get('reason') or 'not observed'}",
                       "derived", evidence)
    applied, detail = _cloud_applied(d, r)
    if not applied:
        return known({"class": "cancel", "basis": f"{detail}; withdrawing it before Flux applies it "
                      "cancels the change"}, "derived", evidence, None)
    card = d["release_report_card"]["value"]
    if card.get("maintenance_required"):
        return known({"class": "forward-fix-or-restore", "basis": "release report card: tenant schema floor "
                      "raised (rollback_boundary=tenant-schema-floor-raised)"}, "derived", evidence, None)
    return known({"class": "image-revert", "basis": f"release report card: rollback_boundary="
                  f"{card.get('rollback_boundary')}; a new signed tag pinning the previous digests is a "
                  "compatible deployment"}, "derived", evidence, None)


# -------------------------------------------------------------- hosts

_DEVBOX_SCRIPT = r"""
set -u
printf '{"hostname":"%s",' "$(hostname)"
printf '"sprintctl_version":"%s",' "$(sprintctl --version 2>/dev/null | awk '{print $NF}')"
printf '"agentops_head":"%s",' "$(git -C {agentops} rev-parse HEAD 2>/dev/null)"
printf '"inbox_launches_enabled":'
python3 - <<'PY_POLICY'
import json
from pathlib import Path
try:
    value = json.loads(Path("{inbox_policy}").expanduser().read_text()).get("launches_enabled")
except (OSError, ValueError, AttributeError):
    value = None
print(json.dumps(value if isinstance(value, bool) else None), end="")
PY_POLICY
printf ','
printf '"profile":'; cat {profile} 2>/dev/null || printf 'null'; printf ','
d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
mkdir "$d/.sprintctl"
printf '{"backend":"served","repo_id":"{repo_id}"}' > "$d/.sprintctl/backend.json"
printf '"doctor":'
out=$(cd "$d" && unset SPRINTCTL_URL && SPRINTCTL_BACKEND=served SPRINTCTL_VUORO_PROFILE={profile} timeout 60 sprintctl doctor --json 2>/dev/null)
if [ -n "$out" ]; then printf '%s' "$out"; else printf 'null'; fi
printf '}\n'
"""


def _doctor_summary(doc: dict[str, Any]) -> dict[str, Any]:
    schema = doc.get("schema") or {}
    ops = schema.get("actual_version")
    return {
        "status": doc.get("status"),
        "backend": schema.get("backend"),
        "schema_status": schema.get("status"),
        "compatible": schema.get("compatible"),
        "credential_resolved": schema.get("credential_resolved"),
        "authenticated_actor": schema.get("authenticated_actor"),
        "endpoint": (schema.get("profile") or {}).get("endpoint"),
        "operation_count": len(ops) if isinstance(ops, list) else ops,
        "findings": [f.get("code") for f in doc.get("findings", [])],
        "sprintctl_version": ((doc.get("provenance") or {}).get("invocation") or {}).get("code_version"),
    }


def _envrc_profile(text: str) -> str:
    match = re.search(r"^\s*export\s+SPRINTCTL_VUORO_PROFILE=(\S+)", text, re.M)
    if not match:
        raise ValueError("no SPRINTCTL_VUORO_PROFILE export")
    return match.group(1).strip("\"'")


def _profile_summary(doc: dict[str, Any]) -> dict[str, Any]:
    return {"id": doc.get("id"), "revision": doc.get("revision"), "target": doc.get("target")}


def _well_formed_holds(holds: Any) -> bool:
    return isinstance(holds, list) and all(
        isinstance(h, dict) and isinstance(h.get("id"), str) and re.fullmatch(r"[a-z0-9][a-z0-9._-]*", h["id"])
        and isinstance(h.get("reason"), str) and h["reason"] for h in holds)


def maintenance_fact(result: dict[str, Any], host: str) -> dict[str, Any]:
    """Read only the host's public outcome summary; old/missing evidence is unknown."""
    def parse(r):
        data = _json_out(r)
        if data.get("schema_version") != "maintenance-health/v1" or data.get("host") != host:
            raise ValueError("maintenance report schema or host identity mismatch")
        checked = datetime.fromisoformat(data["checked_at"].replace("Z", "+00:00"))
        observed = datetime.fromisoformat(r["observed_at"].replace("Z", "+00:00"))
        if checked.tzinfo is None or observed.tzinfo is None:
            raise ValueError("maintenance report needs timezone-aware timestamps")
        age = (observed - checked).total_seconds()
        if age > 1800 or age < -300:
            raise ValueError("maintenance report is stale or its clock is in the future")
        jobs = data.get("jobs")
        if not isinstance(jobs, dict) or not set(HOSTS[host]["maintenance_units"]).issubset(jobs):
            raise ValueError("maintenance report omits required scheduled jobs")
        summary = {}
        for unit, job in jobs.items():
            if (not re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", unit) or not isinstance(job, dict)
                    or job.get("status") not in ("healthy", "degraded")
                    or not isinstance(job.get("problems"), list)
                    or not all(isinstance(p, str) for p in job["problems"])):
                raise ValueError("malformed maintenance job summary")
            healthy = not job["problems"]
            if healthy != (job["status"] == "healthy") or (healthy and not job.get("last_success_at")):
                raise ValueError("maintenance health lacks a successful outcome")
            if job.get("last_success_at"):
                success = datetime.fromisoformat(job["last_success_at"].replace("Z", "+00:00"))
                if success.tzinfo is None or (success - checked).total_seconds() > 300:
                    raise ValueError("maintenance success timestamp is invalid")
                limit = job.get("max_age_hours")
                if type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0:
                    raise ValueError("maintenance freshness limit is invalid")
                if healthy and (checked - success).total_seconds() > limit * 3600:
                    raise ValueError("maintenance success is stale despite a healthy label")
            if healthy and job.get("last_attempt", {}).get("result") == "failed":
                raise ValueError("maintenance attempt failed despite a healthy label")
            next_run = job.get("next_run")
            if next_run is not None and (not isinstance(next_run, dict)
                    or not set(next_run).issubset({"NextElapseUSecRealtime", "NextElapseUSecMonotonic"})
                    or not all(value is None or isinstance(value, str) and len(value) <= 256
                               for value in next_run.values())):
                raise ValueError("malformed maintenance schedule")
            level, since = job.get("incident_level"), job.get("incident_since")
            if level not in (None, "attention", "escalated") or (healthy and (level or since)):
                raise ValueError("maintenance incident contradicts healthy status")
            if level is not None or since is not None:
                if level is None or not isinstance(since, str):
                    raise ValueError("maintenance incident lacks time or level")
                incident = datetime.fromisoformat(since.replace("Z", "+00:00"))
                if incident.tzinfo is None or (incident - checked).total_seconds() > 300:
                    raise ValueError("maintenance incident timestamp is invalid")
            summary[unit] = {key: job.get(key) for key in (
                "status", "problems", "last_success_at", "last_success_age_seconds", "timer",
                "next_run", "incident_since", "incident_level")}
        status = "degraded" if any(j["problems"] for j in summary.values()) else "healthy"
        if data.get("status") != status or data.get("probe_error"):
            raise ValueError("maintenance collection incomplete or status inconsistent")
        return {"status": status, "checked_at": data["checked_at"], "jobs": summary}
    fact = from_probe(result, "artifact", parse)
    if is_known(fact):
        fact["observed_at"] = fact["value"]["checked_at"]
    return fact


def collect_maintenance(probe: Probe, host: str) -> dict[str, Any]:
    path = "/var/lib/maintenance-health/health.json"
    target = HOSTS[host]["ssh"]
    command = (["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target, "cat", path]
               if target else ["cat", path])
    return maintenance_fact(probe.run(f"{host}.maintenance-health", command, timeout=20,
                                      evidence=f"{target + ':' if target else ''}{path}"), host)


def maintenance_check(fact):
    if why := _need(fact):
        return None, why
    data = fact["value"]
    failed = [unit for unit, job in data["jobs"].items() if job["problems"]]
    return data["status"] == "healthy", "maintenance incidents: " + ", ".join(failed)


def collect_infra(probe: Probe, observer_source: dict[str, Any]) -> dict[str, Any]:
    host, target = "infra", HOSTS["infra"]["ssh"]
    prefix = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target]
    identity = probe.run("infra.hostname", [*prefix, "hostname"], timeout=20)
    def parse_hostname(result):
        value = result["stdout"].strip()
        if value != host:
            raise ValueError("infra hostname mismatch")
        return value
    hostname = from_probe(identity, "artifact", parse_hostname)
    version = probe.run("infra.nixos-version", [*prefix, "nixos-version", "--json"], timeout=20)
    running = {"hostname": hostname,
               "nixos_version": from_probe(version, "artifact", _json_out),
               "maintenance_health": collect_maintenance(probe, host)}
    gate = _gate([("host-identity", lambda: (True, "") if is_known(hostname) else (None, hostname["reason"])),
                  ("maintenance-health", lambda: maintenance_check(running["maintenance_health"]))],
                 ["running.hostname", "running.maintenance_health"])
    if is_known(gate) and gate["value"]["gate"] == "none":
        gate["value"]["detail"] = "infra identity and scheduled-job outcomes are healthy; restore readiness is not evaluated"
    return {"id": host, "kind": "host", "desired": {"observer_main_sha": observer_source}, "running": running,
            "usable": {}, "held": {}, "document": {}, "receipts": {},
            "gate": {"next_blocking_gate": gate,
                     "recovery_class": unknown("backup outcomes do not qualify a restore or rollback",
                                               "derived", "infra maintenance scope")}}


def collect_host(probe: Probe, host: str, *, agentops_main: dict[str, Any]) -> dict[str, Any]:
    cfg = HOSTS[host]
    if cfg.get("operations_only"):
        return collect_infra(probe, agentops_main)
    local, current, content_at = ref_current(probe, f"{host}.agentops-main", ROOT, "origin/main", agentops_main)
    ref = local["value"] if is_known(local) else "origin/main"
    where = f"git:agentops@{_short(ref)}"
    desired: dict[str, Any] = {"agentops_main_sha": agentops_main, "record_ref_is_remote_main": current}
    for name, rel in (("environment_record", cfg["environment_record"]), ("client_profile", cfg["profile"])):
        shown = git(probe, f"{host}.{name}", ROOT, "show", f"{ref}:{rel}")
        keep = (("id", "revision", "environment_class", "roles", "constraints", "holds")
                if name == "environment_record"
                else ("id", "revision", "source_environment_id", "target", "required_authorities"))
        # Only present keys: an absent `holds` must stay distinguishable from `holds: []`.
        fact = from_probe(shown, "artifact", lambda r, keep=keep: {
            k: v for k, v in json.loads(r["stdout"]).items() if k in keep})
        fact["evidence"] = f"{where}:{rel}"
        desired[name] = fact
    restamp(desired, ["environment_record", "client_profile"], content_at)
    running: dict[str, Any] = {}
    usable: dict[str, Any] = {}
    if cfg["ssh"] is None:
        version = probe.run(f"{host}.sprintctl-version", ["sprintctl", "--version"], timeout=20)
        running["sprintctl_version"] = from_probe(version, "artifact", lambda r: r["stdout"].split()[-1])
        head = _ref_sha(probe, f"{host}.agentops-head", cfg["agentops_checkout"], "HEAD")
        running["agentops_head"] = head
        envrc = probe.run(f"{host}.envrc", ["grep", "-E", r"^\s*export\s+SPRINTCTL_VUORO_PROFILE=",
                                            str(cfg["envrc"])], timeout=10)
        running["served_profile_path"] = from_probe(envrc, "artifact", lambda r: _envrc_profile(r["stdout"]))
        profile_path = running["served_profile_path"]["value"] or str(DEV_ROOT / "agentops" / cfg["profile"])
        installed = probe.run(f"{host}.installed-profile", ["cat", profile_path], timeout=10)
        running["installed_profile"] = from_probe(installed, "artifact",
                                                  lambda r: _profile_summary(json.loads(r["stdout"])))
        doctor = probe.run(f"{host}.doctor", ["sprintctl", "doctor", "--json"], cwd=cfg["doctor_cwd"],
                           env={"SPRINTCTL_BACKEND": "served", "SPRINTCTL_VUORO_PROFILE": profile_path},
                           unset=("SPRINTCTL_URL",), timeout=90,
                           evidence=f"cd {cfg['doctor_cwd']} && SPRINTCTL_BACKEND=served "
                                    f"SPRINTCTL_VUORO_PROFILE={profile_path} sprintctl doctor --json")
        # doctor exits non-zero on findings yet still emits JSON; parse whenever it did
        if doctor.get("stdout", "").strip().startswith("{"):
            doctor = {**doctor, "ok": True}
        usable["served_doctor"] = from_probe(doctor, "live-api", lambda r: _doctor_summary(_json_out(r)))
        running["reachable"] = known(True, "artifact", "local host", version.get("observed_at"))
    else:
        script = (_DEVBOX_SCRIPT.replace("{profile}", cfg["installed_profile"])
                  .replace("{repo_id}", cfg["repo_id"]).replace("{agentops}", cfg["agentops_checkout"])
                  .replace("{inbox_policy}", cfg["inbox_policy"]))
        remote = probe.run(f"{host}.ssh", ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                           cfg["ssh"], "bash", "-s"], stdin=script, timeout=120,
                           evidence=f"ssh {cfg['ssh']} bash -s <read-only probe: sprintctl --version, "
                                    f"rev-parse {cfg['agentops_checkout']} HEAD, cat {cfg['installed_profile']}, "
                                    f"read only launches_enabled from {cfg['inbox_policy']}, "
                                    "sprintctl doctor --json (served)>")
        envelope = from_probe(remote, "artifact", _json_out)
        running["reachable"] = (
            known(True, "artifact", remote["evidence"], remote.get("observed_at")) if remote.get("ok")
            else unknown(remote.get("error", "ssh failed"), "artifact", remote.get("evidence", "ssh"),
                         remote.get("observed_at")))
        if is_known(envelope):
            value, ev, at = envelope["value"], envelope["evidence"], envelope["observed_at"]
            running["hostname"] = known(value.get("hostname"), "artifact", ev, at)
            running["sprintctl_version"] = known(value.get("sprintctl_version"), "artifact", ev, at)
            running["agentops_head"] = (
                known(value["agentops_head"], "artifact", f"{cfg['ssh']}:{cfg['agentops_checkout']} HEAD", at)
                if value.get("agentops_head")
                else unknown(f"no agentops checkout at {cfg['agentops_checkout']} on {host}", "artifact", ev, at))
            prof = value.get("profile")
            running["installed_profile"] = (
                known(_profile_summary(prof), "artifact", f"{cfg['ssh']}:{cfg['installed_profile']}", at) if prof
                else unknown(f"{cfg['installed_profile']} absent on {host}", "artifact", ev, at))
            usable["served_doctor"] = (
                known(_doctor_summary(value["doctor"]), "live-api", ev + " (via profile on host)", at)
                if value.get("doctor") else unknown("sprintctl doctor produced no JSON", "live-api", ev, at))
        else:
            for name in ("sprintctl_version", "installed_profile", "agentops_head"):
                running[name] = _carry(envelope, "artifact")
            usable["served_doctor"] = _carry(envelope, "live-api")
    if cfg.get("maintenance_units"):
        running["maintenance_health"] = collect_maintenance(probe, host)
    # Host holds are *declared*: they come from the agentops environment record, not from
    # observing the host, and the fact name and evidence say so.
    record = desired.get("environment_record")
    holds = record["value"].get("holds") if is_known(record) else None
    if is_known(record) and "holds" in record["value"] and not _well_formed_holds(holds):
        held = {"declared_host_holds": unknown(
            "the environment record's `holds` is malformed (it must be an array of objects with a "
            "token `id` and a non-empty `reason`), so the declared holds cannot be read",
            "artifact", f"declared (from the agentops record): {record['evidence']}", record["observed_at"])}
    elif is_known(record) and isinstance(holds, list):
        held = {"declared_host_holds": known(
            [h["id"] for h in holds], "artifact",
            f"declared (from the agentops record): {record['evidence']} holds", record["observed_at"])}
    elif is_known(record):
        held = {"declared_host_holds": unknown(
            "the environment record declares no `holds` field, so whether this host is held is not "
            "modelled (an empty `holds: []` would state that nothing is held)", "artifact",
            f"declared (from the agentops record): {record['evidence']}", record["observed_at"])}
    else:
        held = {"declared_host_holds": _carry(record, "artifact")}
    if "inbox_policy" in cfg:
        evidence = f"observed on host: {cfg['ssh']}:{cfg['inbox_policy']} launches_enabled"
        enabled = envelope["value"].get("inbox_launches_enabled") if is_known(envelope) else None
        held["inbox_launches_disabled"] = (
            known(not enabled, "artifact", evidence, envelope.get("observed_at"))
            if isinstance(enabled, bool) else
            unknown("inbox adapter launches_enabled is absent, unreadable or not a boolean"
                    if is_known(envelope) else envelope["reason"],
                    "artifact", evidence, envelope.get("observed_at")))
    env = {"id": host, "kind": "host", "desired": desired, "running": running, "usable": usable,
           "held": held, "document": {}, "receipts": {}}
    env["gate"] = derive_host_gate(env)
    return env


def derive_host_gate(env: dict[str, Any]) -> dict[str, Any]:
    d, r, u, h = env["desired"], env["running"], env["usable"], env["held"]

    def reachable():
        if (why := _need(r.get("reachable"))):
            return None, why
        return bool(r["reachable"]["value"]), "host unreachable"

    def agentops_current():
        if (why := _need(r.get("agentops_head"), d.get("agentops_main_sha"))):
            return None, why
        have, want = r["agentops_head"]["value"], d["agentops_main_sha"]["value"]
        return have == want, f"agentops checkout HEAD {_short(have)} != main {_short(want)}"

    def profile():
        if (why := _need(r.get("installed_profile"), d.get("client_profile"))):
            return None, why
        have, want = r["installed_profile"]["value"], d["client_profile"]["value"]
        ok = have["revision"] == want["revision"] and have["id"] == want["id"]
        return ok, f"installed client profile {have['id']} rev {have['revision']} != declared {want['id']} rev {want['revision']}"

    def doctor():
        if (why := _need(u.get("served_doctor"))):
            return None, why
        doc = u["served_doctor"]["value"]
        return doc["status"] == "ok" and doc["compatible"] is True, \
            f"served doctor status={doc['status']} compatible={doc['compatible']} findings={doc['findings']}"

    host_holds = ("declared_host_holds",) + (
        ("inbox_launches_disabled",) if "inbox_policy" in HOSTS[env["id"]] else ())
    gate = _gate([("desired-current", lambda: current_check(d.get("record_ref_is_remote_main"),
                                                            "local agentops origin/main")),
                  ("reachable", reachable), ("agentops-current", agentops_current),
                  ("client-profile", profile), ("served-doctor", doctor),
                  ("holds", lambda: holds_check(h, host_holds)),
                  *([("maintenance-health", lambda: maintenance_check(r.get("maintenance_health")))]
                    if HOSTS[env["id"]].get("maintenance_units") else [])],
                 ["desired.record_ref_is_remote_main", "running.reachable", "running.agentops_head",
                  "desired.agentops_main_sha", "running.installed_profile", "desired.client_profile",
                  "usable.served_doctor", *(f"held.{name}" for name in host_holds),
                  *(["running.maintenance_health"] if HOSTS[env["id"]].get("maintenance_units") else [])])
    if is_known(gate) and gate["value"]["gate"] == "none":
        gate["value"]["detail"] += "; host checks cover served-client usability and observed holds; " \
                                  "inbox launch qualification is not evaluated"
    evidence = "derived from usable.served_doctor (compatible, schema_status)"
    why = _need(u.get("served_doctor"))
    if why:
        recovery = unknown(why, "derived", evidence)
    elif u["served_doctor"]["value"]["compatible"] is True:
        recovery = known({"class": "image-revert", "basis": "the installed client is compatible with "
                          "the served catalog; reinstalling the previous pinned client within the same "
                          "protocol range is a compatible deployment"}, "derived", evidence, None)
    elif u["served_doctor"]["value"]["compatible"] is False:
        recovery = known({"class": "forward-fix-or-restore", "basis": "the installed client is "
                          "incompatible with the served catalog; upgrade the client forward"},
                         "derived", evidence, None)
    else:
        recovery = unknown("served doctor did not report compatibility (" +
                           ", ".join(u["served_doctor"]["value"]["findings"] or ["no findings"]) + ")",
                           "derived", evidence)
    return {"next_blocking_gate": gate, "recovery_class": recovery}


# ---------------------------------------------------------------- report


def _walk_facts(env: dict[str, Any]):
    for section in ("desired", "running", "usable", "held", "document", "gate"):
        for name, fact in env.get(section, {}).items():
            yield f"{section}.{name}", fact
    for name, fact in env.get("receipts", {}).items():
        yield f"receipts.{name}", fact


def stamp_derived(env: dict[str, Any]) -> None:
    """Facts not tied to one probe (derived ones, static unknowns) take the environment's
    newest probe time, so a replayed report is byte-for-byte reproducible."""
    stamps = [f["observed_at"] for _, f in _walk_facts(env) if f.get("observed_at")]
    latest = max(stamps) if stamps else _now()
    for _, fact in _walk_facts(env):
        if not fact.get("observed_at"):
            fact["observed_at"] = latest


def summarize(env: dict[str, Any]) -> dict[str, Any]:
    facts = list(_walk_facts(env))
    unknowns = [{"fact": path, "reason": fact["reason"]} for path, fact in facts if fact["status"] == "unknown"]
    return {"facts": len(facts), "known": len(facts) - len(unknowns), "unknown": unknowns}


def build_report(probe: Probe, envs: list[str], *, fetch: bool,
                 progress: Callable[[str, float], None] | None = None) -> dict[str, Any]:
    if not probe.replay:  # every designated credential is known before any result is stored
        probe.register_secret(_workspace_credential(VUORO_CLOUD["profile"])[0])
        probe.register_secret(_read_credential(VUORO_CLOUD["operator_token_file"], "operator credential")[0])
    if fetch and any(e in HOSTS or e == "vuoro-cloud" for e in envs):
        git(probe, "agentops.fetch", ROOT, "fetch", "--quiet", "origin", "main", timeout=60)
    agentops_url = probe.run("agentops.remote-url", ["git", "-C", str(ROOT), "remote", "get-url", "origin"],
                             timeout=10)
    if agentops_url.get("ok"):
        agentops_main = ls_remote_head(probe, "agentops.ls-remote", agentops_url["stdout"].strip())
    else:
        agentops_main = unknown(agentops_url.get("error", "no origin remote"), "live-api",
                                agentops_url.get("evidence", "git remote get-url origin"))
    head = _ref_sha(probe, "agentops.head", ROOT, "HEAD")

    def collect(env_id: str) -> dict[str, Any]:
        started = time.monotonic()
        if env_id == "vuoro-shared":
            env = collect_vuoro_shared(probe, fetch=fetch)
        elif env_id == "vuoro-cloud":
            env = collect_vuoro_cloud(probe, fetch=fetch, agentops_main=agentops_main)
        else:
            env = collect_host(probe, env_id, agentops_main=agentops_main)
        if progress:
            progress(env_id, time.monotonic() - started)
        return env

    # Live probes are I/O bound (ssh, kubectl, http) and independent per environment, so run
    # them side by side. A fetch rewrites shared refs and a replay is instant: stay sequential.
    if len(envs) > 1 and not probe.replay and not fetch:
        with ThreadPoolExecutor(max_workers=len(envs)) as pool:
            try:
                out = list(pool.map(collect, envs))
            except KeyboardInterrupt:
                probe.stop()  # or leaving the pool waits for every running probe
                raise
    else:
        out = [collect(env_id) for env_id in envs]
    # Stamped after collection, in input order, so a fact shared by environments (agentops_main)
    # gets the same time on every run.
    for env in out:
        stamp_derived(env)
        env["summary"] = summarize(env)
    stamps = [f["observed_at"] for env in out for _, f in _walk_facts(env)]
    generated = max(stamps) if probe.replay and stamps else _now()
    return with_overall({"schema_version": SCHEMA_VERSION, "generated_at": generated,
                         "mode": probe.mode,
                         "generator": {"tool": "agentops estate status", "agentops_sha": head.get("value")},
                         "environments": out})


REPORT_SCHEMA = "agentops.estate-status/v1"  # the operator-interface spelling of schema_version
BRIEF_REASONS = 3
BRIEF_ENVIRONMENTS = 12


def render_brief(report: dict[str, Any], *, warning: str | None = None,
                 elapsed: float | None = None) -> str:
    """The default human view, at most 24 lines: verdict, one line per environment (blocked
    first), the top reasons, the next command and where the full report is."""
    roll = report.get("overall") or overall(report)
    lines = render_verdict(report, elapsed)[:1]
    if warning:
        lines.append(_cell(warning.removeprefix("> **Warning:** "), 96))
    order = {"blocked": 0, "unknown": 1, "clear": 2}
    rows = sorted(roll["environments"], key=lambda r: order[r["state"]])  # stable within a state
    width = max((len(_plain(row["id"])) for row in rows), default=0)
    usable_by_env = {env["id"]: env.get("usable", {}) for env in report["environments"]}
    cloud_access_unverified = False
    for row in rows[:BRIEF_ENVIRONMENTS]:
        gate = row["gate"] or ("unknown" if row["state"] == "unknown" else "none")
        access = ""
        if row["id"] == "vuoro-cloud" and row["state"] == "clear":
            usable = usable_by_env[row["id"]]
            for name in ("handshake", "catalog"):
                fact = usable.get(name)
                if not isinstance(fact, dict) or not is_known(fact):
                    access = "; workspace access unverified"
                    cloud_access_unverified = True
                    break
        lines.append(f"  {STATE_MARK[row['state']]} {_plain(row['id']):<{width}}  {row['state']:<8} "
                     f"gate {_plain(gate)}; recovery {_plain(row['recovery_class'] or 'unknown')}{access}")
    if len(rows) > BRIEF_ENVIRONMENTS:
        lines.append(f"  … {len(rows) - BRIEF_ENVIRONMENTS} more (agentops estate status --all)")
    open_rows = [r for r in rows if r["state"] != "clear"]
    if open_rows:
        lines.append("")
        for row in open_rows[:BRIEF_REASONS]:
            lines.append(f"  {_plain(row['id'])}: {_cell(row['detail'], 80)}")
        if len(open_rows) > BRIEF_REASONS:
            lines.append(f"  … {len(open_rows) - BRIEF_REASONS} more")
    next_step = "nothing to fix"
    if open_rows:
        next_step = _plain(open_rows[0]["next"][0])
    elif cloud_access_unverified:
        next_step = "agentops estate status --env vuoro-cloud --all"
    lines += ["", f"next: {next_step}", "full report: agentops estate status --all"]
    return "\n".join(lines) + "\n"


def with_overall(report: dict[str, Any]) -> dict[str, Any]:
    """The report with its roll-up placed before the (long) environments, where a reader sees it."""
    rest = {k: v for k, v in report.items() if k not in ("overall", "environments")}
    version = rest.pop("schema_version", SCHEMA_VERSION)
    rest.pop("schema", None)
    head = {"schema_version": version, **({"schema": REPORT_SCHEMA} if version == SCHEMA_VERSION else {})}
    return {**head, **rest, "overall": overall(report), "environments": report["environments"]}


def _gates(env: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The environment's gate and recovery facts; a saved report lacking them reads as unknown."""
    gate = env.get("gate") or {}
    missing = unknown("not present in this report", "derived", "saved report")
    return gate.get("next_blocking_gate") or missing, gate.get("recovery_class") or missing


def overall(report: dict[str, Any]) -> dict[str, Any]:
    """Roll the per-environment gates up: ``clear`` (no gate blocks), ``unknown`` (a gate could
    not be evaluated) or ``blocked``, with the read-only command that shows why. Derived from
    the gates, so a saved report that predates it can be given one."""
    rows = []
    for env in report["environments"]:
        gate, recovery = _gates(env)
        if not is_known(gate):
            state, name, detail = "unknown", None, gate["reason"]
        elif gate["value"]["gate"] == "none":
            state, name, detail = "clear", None, None
        else:
            state, name, detail = "blocked", gate["value"]["gate"], gate["value"]["detail"]
        row = {"id": env["id"], "state": state, "gate": name, "detail": detail,
               "recovery_class": recovery["value"]["class"] if is_known(recovery) else None}
        if state != "clear":
            row["next"] = [f"agentops estate status --env {env['id']}"]
            if name == "desired-current" or "remote-tracking" in (detail or ""):
                row["next"].append(f"agentops estate status --env {env['id']} --fetch")
        rows.append(row)
    counts = {state: sum(r["state"] == state for r in rows) for state in ("clear", "unknown", "blocked")}
    verdict = "blocked" if counts["blocked"] else "unknown" if counts["unknown"] else "clear"
    return {"verdict": verdict, "counts": counts, "environments": rows}


# ---------------------------------------------------------------- markdown


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CONTROL_KEEP_NL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


def _plain(value: Any) -> str:
    """Text safe for a terminal: C0/C1 control characters and DEL become spaces."""
    return _CONTROL.sub(" ", value if isinstance(value, str) else str(value))


def _scalar(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _cell(value: Any, limit: int = 160) -> str:
    """One table cell. Text is clipped with an ellipsis; a structure is summarized whole
    (`a=1, b=[3], +2 more`), never cut mid-JSON. The full value is in the --json report."""
    if isinstance(value, str):
        text = value
    elif isinstance(value, dict):
        parts = [f"{k}=" + (_scalar(v) if not isinstance(v, (dict, list)) else
                            f"[{len(v)}]" if isinstance(v, list) else f"{{{len(v)}}}")
                 for k, v in sorted(value.items())]
        text = _fit(parts, limit)
    elif isinstance(value, list):
        text = _fit([_scalar(v) if not isinstance(v, (dict, list)) else "{…}" for v in value], limit) \
            if all(not isinstance(v, (dict, list)) for v in value) else f"{len(value)} items"
    else:
        text = _scalar(value)
    text = _plain(text).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fit(parts: list[str], limit: int) -> str:
    """Join whole parts while they fit, then say how many were left out."""
    shown: list[str] = []
    for i, part in enumerate(parts):
        if shown and len(", ".join([*shown, part])) + len(f", +{len(parts) - i} more") > limit:
            return ", ".join(shown) + f", +{len(parts) - i} more"
        shown.append(part)
    return ", ".join(shown)


def report_age_warning(report: dict[str, Any], now: datetime | None = None) -> str:
    """Rendering a saved report: say how old it is, since every fact is as of then."""
    now = now or datetime.now(UTC)
    try:
        generated = datetime.fromisoformat(report["generated_at"].replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return "> **Warning:** saved report without a readable generated_at; its age is unknown."
    minutes = int((now - generated).total_seconds() // 60)
    age = f"{minutes // 1440}d {minutes % 1440 // 60}h" if minutes >= 1440 else f"{minutes // 60}h {minutes % 60}m"
    return (f"> **Warning:** rendered from a saved report generated {report['generated_at']} "
            f"({age} ago). Every fact is as of its observed_at; rerun `agentops estate status` "
            "for current state.")


def saved_report_age(report: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Machine-readable age of a saved report (`--from ... --json`)."""
    now = now or datetime.now(UTC)
    try:
        generated = datetime.fromisoformat(report["generated_at"].replace("Z", "+00:00"))
        seconds = max(0, int((now - generated).total_seconds()))
    except (KeyError, ValueError, AttributeError):
        seconds = None
    return {"rendered_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "age_seconds": seconds,
            "warning": report_age_warning(report, now).removeprefix("> **Warning:** ")}


STATE_MARK = {"clear": "●", "unknown": "◌", "blocked": "✗"}


def render_verdict(report: dict[str, Any], elapsed: float | None = None) -> list[str]:
    """The answer first: `Estate: ✗ blocked · 2 clear, 1 unknown, 1 blocked · 12.3s`, then one
    line per environment that is not clear, each with the command that shows why."""
    roll = report.get("overall") or overall(report)
    counts = roll["counts"]
    took = f" · {elapsed:.1f}s" if elapsed is not None else ""
    lines = [f"Estate: {STATE_MARK[roll['verdict']]} {roll['verdict']} · "
             f"{counts['clear']} clear, {counts['unknown']} unknown, {counts['blocked']} blocked "
             f"of {len(roll['environments'])}{took}"]
    width = max((len(_plain(row["id"])) for row in roll["environments"]), default=0)
    for row in roll["environments"]:
        if row["state"] == "clear":
            continue
        why = row["detail"] if row["state"] == "unknown" else f"{row['gate']}: {row['detail']}"
        lines += [f"  {STATE_MARK[row['state']]} {_plain(row['id']):<{width}}  {row['state']:<8} {_cell(why, 96)}",
                  *(f"    next: {_plain(cmd)}" for cmd in row["next"])]
    return lines


def render_markdown(report: dict[str, Any], *, warning: str | None = None,
                    elapsed: float | None = None) -> str:
    lines = [*render_verdict(report, elapsed), "", f"# Estate status ({report['generated_at']})", ""]
    if warning:
        lines += [warning, ""]
    lines += [f"Generated by `{report['generator']['tool']}` at agentops "
              f"`{_short(report['generator'].get('agentops_sha'))}`, mode `{report['mode']}`. "
              "`unknown` is a result, not an error: each one carries its reason.", "",
              "| Environment | Next blocking gate | Recovery class | Known / facts |",
              "|---|---|---|---|"]
    for env in report["environments"]:
        gate, rec = _gates(env)
        gate_txt = _cell(gate["value"]["gate"]) if is_known(gate) else "unknown"
        rec_txt = _cell(rec["value"]["class"]) if is_known(rec) else "unknown"
        lines.append(f"| {_cell(env['id'])} | {gate_txt} | {rec_txt} | "
                     f"{env['summary']['known']} / {env['summary']['facts']} |")
    for env in report["environments"]:
        lines += ["", f"## {_plain(env['id'])} ({_plain(env['kind'])})", ""]
        if env.get("operator_self_use"):
            lines.append(f"- **Operator self-use:** {env['operator_self_use']['label']}")
        gate, rec = _gates(env)
        lines.append(f"- **Next blocking gate:** " + (
            f"`{gate['value']['gate']}` — {gate['value']['detail']}" if is_known(gate)
            else f"unknown — {gate['reason']}"))
        lines.append(f"- **Recovery class:** " + (
            f"`{rec['value']['class']}` — {rec['value']['basis']}" if is_known(rec)
            else f"unknown — {rec['reason']}"))
        for section in ("desired", "running", "usable", "held", "document"):
            facts = env.get(section) or {}
            if not facts:
                continue
            lines += ["", f"### {section.capitalize()}", "",
                      "| Fact | Value | Source | Observed | Evidence |", "|---|---|---|---|---|"]
            previous = None
            for name, fact in facts.items():
                value = fact["value"] if is_known(fact) else f"**unknown**: {fact['reason']}"
                evidence = "ditto" if fact["evidence"] == previous else _cell(fact["evidence"], 120)
                previous = fact["evidence"]
                lines.append(f"| {name} | {_cell(value, 220 if not is_known(fact) else 160)} | "
                             f"{fact['source']} | {fact['observed_at']} | {evidence} |")
        rows = [(name, fact) for name, fact in (env.get("receipts") or {}).items()]
        if rows:
            lines += ["", "### Qualification receipts", ""]
            for name, fact in rows:
                if not is_known(fact):
                    lines.append(f"- {name}: **unknown** — {fact['reason']}")
                    continue
                lines.append(f"- {name} ({len(fact['value'])}, `{_cell(fact['evidence'], 100)}`):")
                for row in fact["value"]:
                    lines.append(f"  - `{row['context_id']}` depth {row['depth']} @ "
                                 f"`{_short(row['implementation_sha'])}` claims {_cell(row['claims'], 100)}")
        if env["summary"]["unknown"]:
            lines += ["", "### Unknown facts", ""]
            lines += [f"- `{u['fact']}`: {u['reason']}" for u in env["summary"]["unknown"]]
    return _CONTROL_KEEP_NL.sub(" ", "\n".join(lines) + "\n")


# ---------------------------------------------------------------- CLI


def _saved_report_problem(report: Any) -> str | None:
    """First structural reason a --from file cannot be rendered, or None. Only what the
    renderers rely on is checked; unknown extra fields are left to the emit guard."""
    if not isinstance(report, dict):
        return f"top level is {type(report).__name__}, not an object"
    if not isinstance(report.get("generated_at"), str):
        return "generated_at is missing or not a string"
    if not isinstance(report.get("environments"), list):
        return "environments is missing or not a list"
    for i, env in enumerate(report["environments"]):
        if not isinstance(env, dict) or not isinstance(env.get("id"), str) or not env["id"]:
            return f"environments[{i}] has no string id"
        for section in ("desired", "running", "usable", "held", "document", "receipts"):
            if not isinstance(env.get(section, {}), dict):
                return f"environments[{i}].{section} is not an object"
        for path, fact in _walk_facts(env):
            if fact == GUARD_PLACEHOLDER:  # a field an earlier emission redacted
                continue
            if not isinstance(fact, dict) or fact.get("status") not in ("known", "unknown"):
                return f"environments[{i}] fact {path} has no known/unknown status"
            if fact["status"] == "unknown" and not isinstance(fact.get("reason"), str):
                return f"environments[{i}] fact {path} is unknown without a reason"
    return None


def load_saved_report(path: Path) -> tuple[dict[str, Any] | None, str]:
    """A saved report for --from, or the one-line reason it cannot be used. A report that
    predates `gate` still loads (it reads as unknown)."""
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        return None, f"cannot read {path}: {type(error).__name__}"
    problem = _saved_report_problem(report)
    if problem:
        return None, f"{path} is not an estate-status/v1 report: {_plain(problem)}"
    return report, ""


def _positive_seconds(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return value


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["status"]:  # `agentops estate status ...` arrives as `status ...`
        args = args[1:]
    parser = argparse.ArgumentParser(
        prog="agentops estate status",
        description="Read-only per-environment desired/running/usable/held status with evidence. "
                    "Probes take 10-20 s live; --env scopes to one environment.",
        epilog="Examples:\n"
               "  agentops estate status                  # verdict, one line per environment, next step\n"
               "  agentops estate status --all            # the full evidence report\n"
               "  agentops estate status --env devbox     # one environment, faster\n"
               "  agentops estate status --json           # estate-status/v1 for agents (has `overall`)\n"
               "  agentops estate status --exit-code      # for scripts: 1 blocked, 3 unknown\n\n"
               "Exit status: 0 ok; with --exit-code also 1 a gate blocks, 3 a gate is unknown;\n"
               "2 usage.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", action="append", choices=ENVIRONMENTS,
                        help="environment to report (repeatable; default: all)")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="emit estate-status/v1 JSON")
    output.add_argument("--markdown", action="store_true", help="emit Markdown (the default)")
    parser.add_argument("--exit-code", action="store_true",
                        help="exit 1 when a gate blocks, 3 when one is unknown (default: always 0)")
    parser.add_argument("--from", dest="from_file", type=Path, metavar="FILE",
                        help="render a saved estate-status/v1 JSON report instead of probing")
    parser.add_argument("--fetch", action="store_true",
                        help="git fetch the deploying repos' remote-tracking refs first")
    parser.add_argument("--all", action="store_true", dest="full",
                        help="print the full Markdown report instead of the short summary")
    parser.add_argument("--record", type=Path, metavar="DIR", help="write every probe result (redacted) to DIR")
    parser.add_argument("--replay", type=Path, metavar="DIR", help="answer every probe from fixtures in DIR")
    parser.add_argument("--limit", type=_positive_seconds, default=REPORT_LIMIT_SECONDS, metavar="SECONDS",
                        help="stop probing after this long; what was not read is unknown (default: %(default)s)")
    ns = parser.parse_args(args)
    started = time.monotonic()
    elapsed = None
    if ns.from_file:
        report, problem = load_saved_report(ns.from_file)
        if report is None:
            print(f"agentops estate status: {problem}", file=sys.stderr)
            return 2
        if ns.env:
            kept = [i for i, e in enumerate(report["environments"]) if e["id"] in ns.env]
            report["environments"] = [report["environments"][i] for i in kept]
            if "guard_redactions" in report:
                report["guard_redactions"] = remap_guard_paths(report["guard_redactions"], kept)
    else:
        if ns.record and ns.replay:
            parser.error("--record and --replay are exclusive")
        probe = Probe(record=ns.record, replay=ns.replay, limit_seconds=ns.limit)
        envs = ns.env or list(ENVIRONMENTS)
        progress = None
        if sys.stderr.isatty() and not ns.replay:
            print(f"probing {len(envs)} environment(s): {', '.join(envs)}", file=sys.stderr)
            progress = lambda env_id, seconds: print(f"  ● {env_id} done in {seconds:.1f}s", file=sys.stderr)
        report = build_report(probe, envs, fetch=ns.fetch and not ns.replay, progress=progress)
        elapsed = None if ns.replay else time.monotonic() - started  # replays stay reproducible
    if ns.from_file:
        report["saved_report_age"] = saved_report_age(report)
        report = with_overall(report)  # derived from the gates; older saved reports lack it
    report = guard_report(report)
    if ns.json:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=False) + "\n")
    else:
        render = render_markdown if ns.full else render_brief
        sys.stdout.write(render(report, warning=report_age_warning(report) if ns.from_file else None,
                                elapsed=elapsed))
    if ns.exit_code:
        verdict = report["overall"]["verdict"]
        return {"blocked": 1, "unknown": 3}.get(verdict, 0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
