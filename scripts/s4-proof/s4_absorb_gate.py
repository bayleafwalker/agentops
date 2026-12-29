"""Absorb pre-merge gate: does an outage change the effective state?

Three histories apply the same recorded request bytes to copies of one seeded
authority. "online" never loses its authority. "outage" is killed before the
first request, and the evidence expires and an input changes before it is back.
"crash" is killed after every commit, before the reply. The owner's complete
Work schema and its derived evaluation must then agree field by field.

Called by s4-offline-causal-proof.py, whose fixture and helpers arrive as `h`.
Everything is synthetic, local and removed by the caller.
"""
import copy
import datetime as dt
import hashlib
import json
import os
import re
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from sprintctl.evidence_evaluation import chain_tail

HISTORIES = ('online', 'outage', 'crash')
REFUSALS = ('mutation', 'stale', 'concurrent')
STAGES = ('reserve', 'evidence', 'proposal')
OPERATIONS = {'reserve-sync': 'work.reservation.reserve-v1', 'sync': 'work.batch.apply',
              'evidence-sync': 'work.evidence.append-v1', 'proposal-sync': 'work.effect.propose-bound-v1'}
APPLIER = ['work:read', 'work.effect.get', 'work.effect.accept', 'work.effect.mark-applied']
WINDOW_SECONDS = 75

# The only differences that are allowed, by exact field. Everything else that
# differs, now or in a later schema, fails the gate until someone decides here
# what it means. A field is replaced by a marker, never dropped, so "set in one
# history, empty in the other" still fails.
RECEIPT_TIMES = frozenset("""
event.created_at evidence_item.created_at work_decision.created_at work_item.updated_at ingest_record.ingested_at ingest_record.occurred_at ingest_record.producer_created_at
ingest_stream.created_at release_commit.observed_at reservation.created_at reservation.last_activity_at
work_effect_attempt.created_at work_effect_attempt.redeemed_at work_effect_attempt.authorization_body.acceptance.accepted_at
work_effect_attempt.authorization_body.expires_at work_effect_attempt_event.created_at
work_effect_attempt_event.payload.authorization.acceptance.accepted_at work_effect_attempt_event.payload.authorization.expires_at
work_effect_intent.accepted_at work_effect_intent.created_at work_idempotency_ledger.created_at
work_idempotency_ledger.result.created_at work_idempotency_ledger.result.last_activity_at work_idempotency_ledger.result.activity_age_seconds
work_idempotency_ledger.result.intent.created_at
work_idempotency_ledger.result.authorization.acceptance.accepted_at work_idempotency_ledger.result.authorization.expires_at
work_idempotency_ledger.result.receipt.created_at work_idempotency_ledger.result.receipt.payload.authorization.acceptance.accepted_at
work_idempotency_ledger.result.receipt.payload.authorization.expires_at
""".split())
# Digests over content that holds one of those times or a generated id. They may
# differ between histories, but row_errors() recomputes every one of them.
DEPENDENT_DIGESTS = frozenset("""
ingest_record.record_sha256 work_effect_attempt.authorization_body.target_digest work_effect_attempt.request_digest
work_effect_attempt.target_digest work_effect_attempt_event.event_digest work_effect_attempt_event.previous_event_digest
work_effect_attempt_event.payload.authorization.target_digest work_effect_attempt_event.payload.target_digest
work_idempotency_ledger.request_digest work_idempotency_ledger.result.authorization.target_digest
work_idempotency_ledger.result.receipt.event_digest work_idempotency_ledger.result.receipt.previous_event_digest
work_idempotency_ledger.result.receipt.payload.target_digest work_idempotency_ledger.result.receipt.payload.authorization.target_digest
""".split())
MARKERS = {**dict.fromkeys(RECEIPT_TIMES, '<receipt time>'), **dict.fromkeys(DEPENDENT_DIGESTS, '<dependent digest>')}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def request_digest(tool, arguments, binding=None, without=()):
    body = {k: v for k, v in {**arguments, **(binding or {})}.items() if k not in {'idempotency_key', *without}}
    return sha256(tool + '\n' + canonical(body))


def stored_time(value):
    """A database time in the form the owner puts into digests and receipts."""
    return None if value is None else instant(dt.datetime.fromisoformat(value))


def instant(value):
    return value.astimezone(dt.timezone.utc).isoformat().replace('+00:00', 'Z')


def file_digest(path):
    return 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()


def differences(left, right, path=''):
    """Every differing leaf, so a failure names the field."""
    if isinstance(left, dict) and isinstance(right, dict):
        return [d for k in sorted(left.keys() | right.keys())
                for d in ([f'{path}.{k}: only one side'] if (k in left) != (k in right)
                          else differences(left[k], right[k], f'{path}.{k}'))]
    if isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
        return [d for i, (a, b) in enumerate(zip(left, right)) for d in differences(a, b, f'{path}[{i}]')]
    if type(left) is type(right) and left == right:
        return []
    return [f'{path}: {json.dumps(left, default=str)[:160]} != {json.dumps(right, default=str)[:160]}']


class CrashProxy:
    """Commit upstream, kill the authority, and never deliver the reply."""

    def __init__(self, h, authority):
        self.remaining, self.crashed, self.dead, proxy = set(OPERATIONS.values()), [], threading.Event(), self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def forward(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                headers = {k: v for k, v in self.headers.items() if k.lower() not in {'host', 'connection'}}
                with httpx.Client(verify=h.tls, trust_env=False, timeout=15) as upstream:
                    response = upstream.request(self.command, authority.endpoint + self.path, headers=headers, content=raw)
                operation = json.loads(raw).get('operation') if raw else None
                if operation in proxy.remaining and response.status_code == 200:
                    proxy.remaining.remove(operation)
                    kill(h, authority)
                    proxy.crashed.append(operation)
                    proxy.dead.set()
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                self.send_response(response.status_code)
                self.send_header('Content-Type', response.headers.get('content-type', 'application/json'))
                self.send_header('Content-Length', str(len(response.content)))
                self.end_headers()
                self.wfile.write(response.content)
            do_GET = do_POST = forward

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(h.ROOT / 'tls.crt', h.ROOT / 'tls.key')
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.endpoint = f'https://localhost:{self.server.server_address[1]}'
        h.PROXIES.append(self.server)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def kill(h, authority):
    """SIGKILL, not a graceful stop: the process gets no chance to tidy up."""
    h.command(['docker', 'kill', '--signal', 'KILL', authority.container])
    authority.process.wait(timeout=15)
    authority.process = None


def unreachable(authority):
    try:
        authority.client.get('/health/ready')
    except httpx.TransportError:
        return True
    return False


def build_requests(h):
    """One set of request bytes, authored once and shared by all histories."""
    folder = h.ROOT / 'absorb-requests'
    folder.mkdir()
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=WINDOW_SECONDS)
    begins = '2026-10-09T00:00:00Z'
    windows = [
        {'basis': 'bounded', 'valid_from': begins, 'valid_until': instant(expires), 'component_digests': {}},
        {'basis': 'until_inputs_change', 'valid_from': begins, 'valid_until': None,
         'component_digests': {'harmless.txt': file_digest(h.git / 'harmless.txt'), 'project.toml': file_digest(h.git / 'project.toml')}},
        {'basis': 'indefinite', 'valid_from': begins, 'valid_until': None, 'component_digests': {}},
    ]
    evidence, items = [], []
    for position, window in enumerate(windows):
        # The last item claims completion. An authored claim must never turn
        # into an execution fact, however it reached the authority.
        claims = [{'claim_type': 'effect_completed', 'subject': 'absorb-effect', 'grant_id': None,
                   'freshness': None, 'confirms': None, 'detail': {}}] if position == 2 else []
        entry = {'run_id': h.RUN, 'item_id': f'absorb-evidence-{position}', 'kind': 'test', 'ref': 'local:harmless.txt',
                 'digest': file_digest(h.git / 'harmless.txt'), 'collector': 's4-fixture', 'validity': window, 'claims': claims,
                 'provenance': {}, 'chain_seq': position, 'chain_prev_digest': chain_tail(items)['entry_digest'] if items else None,
                 'idempotency_key': f'absorb-evidence-{position}'}
        evidence.append(entry)
        items.append(entry)
    reserve = {'schema_version': 'native-reserve-request/v1', 'operation': 'work.reservation.reserve-v1',
               'idempotency_key': 'absorb-reserve', 'arguments': {
                   'item_id': h.ITEM, 'actor': h.REPO, 'session_id': 'absorb', 'role': 'execution', 'interrupt_existing': False,
                   'expected_revision': h.REVISION, 'acceptance_contract': h.RELEASE['acceptance_contract']}}
    basis = {'expected_revision': h.REVISION, 'release_digest': h.pre['release_digest'], 'reserve_idempotency_key': 'absorb-reserve',
             'commit_sha': h.ABSORB_COMMIT, 'evidence_tail': chain_tail(items)}
    proposals = [{'schema_version': 'native-bound-proposal-request/v1', 'operation': 'work.effect.propose-bound-v1', 'arguments': {
        'run_id': h.RUN, 'item_id': h.ITEM, 'repository': 'https://github.com/example/s4-fixture', 'base_commit': h.BASE,
        'title': title, 'rationale': 'Synthetic absorb gate', 'unified_diff': h.ABSORB_DIFF,
        'idempotency_key': key, 'causal_basis': basis}} for title, key in (('Used then lost', 'absorb-used'), ('Use never recorded', 'absorb-unrecorded'))]
    requests = {'reserve': [reserve], 'evidence': evidence, 'proposal': proposals}
    paths = {stage: [] for stage in STAGES}
    for stage, documents in requests.items():
        for position, document in enumerate(documents):
            paths[stage].append(folder / f'{stage}-{position}.json')
            h.write(paths[stage][-1], document)
    h.write(h.ROOT / 'binding.json', h.BINDING)
    return expires, requests, paths


def queue(h, cli, paths, stage):
    return [cli(stage + '-queue', '--request', str(path), '--run-binding', str(h.ROOT / 'binding.json'))['request_id'] for path in paths[stage]]


def outbox(checkout):
    return sqlite3.connect(checkout / '.sprintctl/authority-command-outbox.db')


def pending(cli):
    return {stage: cli(stage + '-status')[f'pending_{stage}_request_ids'] for stage in STAGES}


def owner_rows(h, authority):
    """Every row of every table in the Work schema, not a chosen list."""
    rows = {}
    with psycopg.connect(h.dsn('s4_work_migration', authority.database), row_factory=dict_row) as c:
        tables = [r['relname'] for r in c.execute("SELECT relname FROM pg_class WHERE relnamespace='work'::regnamespace AND relkind='r' ORDER BY 1")]
        for table in tables:
            found = [r['row'] for r in c.execute(sql.SQL('SELECT to_jsonb(t) AS row FROM work.{} t').format(sql.Identifier(table)))]
            if found:
                rows[table] = found
    return rows


def effective_rows(rows, names):
    """Name generated ids after the request that caused them; mark only MARKERS."""
    names = {**names, **{row['event_id']: 'trailer-record' for row in rows['ingest_record']},
             **{row['origin_stream_id']: 'trailer-stream' for row in rows['ingest_stream']}}
    text = json.dumps(rows, sort_keys=True)
    for generated, name in names.items():
        text = text.replace(generated, name)
    result = json.loads(text)

    def prune(value, path):
        if isinstance(value, dict):
            return {k: prune(v, f'{path}.{k}') for k, v in value.items()}
        if isinstance(value, list):
            return [prune(v, path) for v in value]
        return MARKERS.get(path, value) if value is not None else None
    return {table: sorted((prune(row, table) for row in found), key=lambda r: json.dumps(r, sort_keys=True)) for table, found in result.items()}


def expected_requests(h, requests, attempts):
    """Ledger digest for each request this gate sent, from the request itself."""
    grant = {'client_id': None, 'grant_id': None}
    applier = {**grant, 'principal_id': 'fixture:applier:0', 'workspace_id': 's4-disposable'}
    (reserve,) = requests['reserve']
    expected = {('reservation.reserve-v1', reserve['idempotency_key']):
                request_digest('reservation.reserve-v1', {**reserve['arguments'], 'correlation_ref': None})}
    for entry in requests['evidence']:
        expected['append_evidence', entry['idempotency_key']] = request_digest('append_evidence', entry, None, ('chain_seq', 'chain_prev_digest'))
    for proposal in requests['proposal']:
        expected['propose_effect', proposal['arguments']['idempotency_key']] = request_digest(
            'propose_effect', proposal['arguments'], {'proposal_operation': proposal['operation'], **grant})
    for operation, arguments in attempts:
        expected[operation, arguments['idempotency_key']] = request_digest(operation, arguments, applier)
    return expected


def row_errors(rows, seeded, expected, began, ended):
    """Everything a marker would hide in one history: each marked digest is
    recomputed, each copied time must equal its source, and every other marked
    time must fall inside the history."""
    errors = []

    def same(label, found, wanted):
        if found != wanted:
            errors.append(f'{label}: {json.dumps(found, default=str)[:120]} is not {json.dumps(wanted, default=str)[:120]}')

    # Rows from before the histories split must still be the seeded rows.
    fresh = {}
    for table, found in rows.items():
        old = seeded.get(table, [])
        fresh[table] = [row for row in found if row not in old]
        if table in ('reservation', 'work_idempotency_ledger', 'run', 'work_release'):
            same(table + ' seeded rows', [row for row in old if row not in found], [])

    def times(value, path, label):
        if isinstance(value, dict):
            for key, inner in value.items():
                times(inner, f'{path}.{key}', label)
        elif path in RECEIPT_TIMES and isinstance(value, str):
            moment = dt.datetime.fromisoformat(value)
            moment -= dt.timedelta(days=1) if path.endswith('.expires_at') else dt.timedelta()
            if not began <= moment <= ended:
                errors.append(f'{path}: {value} is outside this history')
    for table, found in fresh.items():
        for row in found:
            times(row, table, table)

    intents = {row['intent_id']: row for row in rows['work_effect_intent']}
    attempts = {row['attempt_id']: row for row in rows['work_effect_attempt']}
    facts = {}
    for row in sorted(rows['work_effect_attempt_event'], key=lambda r: (r['attempt_id'], r['event_seq'])):
        facts.setdefault(row['attempt_id'], []).append({**row, 'created_at': stored_time(row['created_at'])})
    for key, attempt in attempts.items():
        body = attempt['authorization_body']
        target = sha256(canonical({'schema_version': 'sprintctl-effect-attempt-target/v1', 'target': attempt['target']}))
        same('attempt target digest', attempt['target_digest'], target)
        same('authorization target', (body['target'], body['target_digest']), (attempt['target'], target))
        same('authorization digest', attempt['authorization_digest'], sha256(canonical({'schema_version': 'sprintctl-effect-attempt-authorization/v1', **body})))
        same('attempt request digest', attempt['request_digest'], expected.get(('work.effect.attempt-open-v1', attempt['idempotency_key'])))
        same('acceptance time', body['acceptance']['accepted_at'], stored_time(intents[attempt['intent_id']]['accepted_at']))
        previous = None
        for position, fact in enumerate(facts[key]):
            unsigned = {k: v for k, v in fact.items() if k != 'event_digest'}
            same('event position', fact['event_seq'], position)
            same('event chain link', fact['previous_event_digest'], previous)
            same('event digest', fact['event_digest'], sha256(canonical({'schema_version': 'sprintctl-effect-attempt-event/v1', **unsigned})))
            same('event content', fact['payload'], {'authorization': body} if position == 0 else {'target_digest': target})
            previous = fact['event_digest']
    for row in rows['ingest_record']:
        content = {k: row[k] for k in ('origin_stream_id', 'origin_seq', 'event_id', 'schema_version', 'record_class', 'event_type', 'actor',
                                       'runtime_session_id', 'basis_revision', 'correlation_id', 'causation_id', 'payload', 'payload_sha256')}
        content.update(occurred_at=stored_time(row['occurred_at']), created_at=stored_time(row['producer_created_at']))
        same('record digest', row['record_sha256'], sha256(canonical(content)))

    # The ledger keeps the first answer to each request; it must repeat the
    # rows that request made.
    reservations = {row['session_id']: row for row in rows['reservation']}
    for row in fresh['work_idempotency_ledger']:
        tool, result = row['tool'], row['result']
        label = f"ledger {row['idempotency_key']}"
        same(label + ' request digest', row['request_digest'], expected.get((tool, row['idempotency_key'])))
        if tool == 'reservation.reserve-v1':
            source = reservations[result['session_id']]
            # Nothing in these histories counts as reservation activity.
            same('reservation activity time', source['last_activity_at'], source['created_at'])
            same(label + ' times', (result['created_at'], result['last_activity_at']), (stored_time(source['created_at']),) * 2)
            if not 0 <= result['activity_age_seconds'] <= 5:
                errors.append(f"{label} activity age: {result['activity_age_seconds']}")
        elif tool == 'propose_effect':
            same(label + ' creation time', result['intent']['created_at'], stored_time(intents[result['intent']['intent_id']]['created_at']))
        elif 'receipt' in result:
            attempt = attempts[result['receipt']['attempt_id']]
            same(label + ' receipt', result['receipt'], facts[attempt['attempt_id']][result['receipt']['event_seq']])
            same(label + ' authorization', result.get('authorization', attempt['authorization_body']), attempt['authorization_body'])
    return errors


def falsified(rows, seeded):
    """One copy of the rows per marked field, holding a well-formed false value."""
    def spots(value, path):
        if isinstance(value, dict):
            for key, inner in value.items():
                if f'{path}.{key}' in MARKERS and inner is not None:
                    yield f'{path}.{key}', value, key
                else:
                    yield from spots(inner, f'{path}.{key}')
    total = sum(1 for table in rows for row in rows[table] if row not in seeded.get(table, []) for _ in spots(row, table))
    for number in range(total):
        copied = copy.deepcopy(rows)
        path, holder, key = [spot for table in rows for old, row in zip(rows[table], copied[table]) if old not in seeded.get(table, [])
                             for spot in spots(row, table)][number]
        value = holder[key]
        if path in DEPENDENT_DIGESTS:
            holder[key] = sha256(value)
        elif isinstance(value, int):
            holder[key] = value + 3600
        else:
            holder[key] = (dt.datetime.fromisoformat(value) - dt.timedelta(hours=1)).isoformat().replace('+00:00', 'Z')
        yield path, copied


def evaluations(h, authority, expires, tail, checkout):
    """The served derived result, at fixed instants and for real input files."""
    current = {name: file_digest(checkout / name) for name in ('harmless.txt', 'project.toml')}
    captured = {**current, 'harmless.txt': file_digest(h.git / 'harmless.txt')}
    second = dt.timedelta(seconds=1)
    cases = {'before-validity': ('2026-10-08T00:00:00Z', captured), 'last-valid-instant': (instant(expires), captured),
             'expired': (instant(expires + second), captured), 'input-changed': (instant(expires - second), current),
             'input-missing': (instant(expires - second), {'project.toml': current['project.toml']}),
             'expired-and-changed': (instant(expires + second), current)}
    result = {}
    for name, (as_of, inputs) in cases.items():
        result[name] = authority.invoke('work.evidence.evaluate-v1', {
            'run_id': h.RUN, 'subject': 'absorb-effect', 'as_of': as_of, 'current_input_digests': inputs, 'expected_tail': tail,
            'basis': {'item_id': h.ITEM, 'expected_revision': h.REVISION, 'release_digest': h.pre['release_digest']}})
        result[name].pop('observed_at')  # the call's own receipt time
    return result


HARNESS = '''
import json, ssl, sys, time, httpx
endpoint, ca, token, body = sys.argv[1], sys.argv[2], open(sys.argv[3]).read(), json.load(open(sys.argv[4]))
client = httpx.Client(verify=ssl.create_default_context(cafile=ca), trust_env=False, timeout=30,
                      headers={"Authorization": "Bearer " + token, "X-Vuoro-Client-Protocol": "1"})
if body is not None:
    response = client.post(endpoint + "/api/invoke/v1", json=body)
    response.raise_for_status()
    print(json.dumps(response.json()["result"]), flush=True)
else:
    print("null", flush=True)
time.sleep(600)
'''


# What each unresolved effect of effect_histories() must be derived as.
DERIVED = {'absorb-used': ('effect_uncertain', 'authorization-used-outcome-unproven'),
           'absorb-unrecorded': ('unknown', 'authorization-use-not-established')}


def derived_effects(h, authority, expires, tail, checkout, effects):
    """The served derived state of each unresolved effect, by both of its reads.

    Asked at the last instant the evidence is valid and after its expiry: time
    must not change the state. Generated ids are named after their request.
    """
    captured = {name: file_digest(checkout / name) for name in ('harmless.txt', 'project.toml')}
    captured['harmless.txt'] = file_digest(h.git / 'harmless.txt')
    result = {}
    for key, names in effects.items():
        found = {'state-v1': authority.invoke('work.effect.state-v1', {'intent_id': names['intent_id']}, token=h.APPLIER_TOKEN)}
        for case, as_of in (('valid', instant(expires)), ('expired', instant(expires + dt.timedelta(seconds=1)))):
            for field, value in names.items():
                answer = authority.invoke('work.evidence.evaluate-v2', {
                    'run_id': h.RUN, 'subject': 'absorb-effect', 'as_of': as_of, 'current_input_digests': captured, 'expected_tail': tail,
                    'basis': {'item_id': h.ITEM, 'expected_revision': h.REVISION, 'release_digest': h.pre['release_digest']}, field: value})
                for receipt in ('observed_at', 'snapshot_digest'):  # the call's own time; a digest over generated ids
                    h.check(f'{authority.name} {key} evaluation has its {receipt}', bool(answer.pop(receipt)))
                found[f'evaluate-v2 {case} by {field}'] = answer
        text = json.dumps(found, sort_keys=True)
        for field, value in names.items():
            text = text.replace(value, f'{key}-{field}')
        result[key] = json.loads(text)
        state, reason = DERIVED[key]
        for read, answer in result[key].items():
            derived = [(e['effect_state'], e['reason_code']) for e in answer['effects']]
            h.check(f'{authority.name} {key} {read} derives {state}', derived == [(state, reason)])
            if read != 'state-v1':
                h.check(f'{authority.name} {key} {read} asks for reconciliation and grants nothing',
                        (answer['effect_state'], answer['effect_reason_code']) == (state, reason) and answer['reason_codes'][0] == reason
                        and answer['recommendation'] == 'reconcile' and answer['authorizes_execution'] is False)
    return result


def effect_states(derived):
    return {key: {read: [e['effect_state'] for e in answer['effects']] for read, answer in found.items()} for key, found in derived.items()}


def dead_harness(h, authority, arguments):
    """A real process consumes its authorization (or skips that) and is killed."""
    body = None if arguments is None else {
        'schema_version': 'invocation/v1', 'request_id': os.urandom(16).hex(), 'repo_id': h.REPO, 'catalog_revision': authority.revision,
        'operation': 'work.effect.attempt-redeem-v1', 'arguments': arguments}
    h.write(h.ROOT / 'harness.json', body)
    process = subprocess.Popen([sys.executable, '-c', HARNESS, authority.endpoint, str(h.ROOT / 'tls.crt'), str(h.ROOT / 'applier-token'),
                                str(h.ROOT / 'harness.json')], stdout=subprocess.PIPE, text=True)
    h.PROCESSES.append(process)
    receipt = json.loads(process.stdout.readline())
    os.kill(process.pid, signal.SIGKILL)
    h.check(authority.name + ' harness really died before reporting', process.wait(timeout=10) == -signal.SIGKILL)
    return receipt


def effect_histories(h, authority, intents):
    """accepted+used+dead harness, and accepted+missing use receipt."""
    applier = {'token': h.APPLIER_TOKEN}
    names, states, sent, effects = {}, {}, [], {}
    for key, used in (('absorb-used', True), ('absorb-unrecorded', False)):
        intent = intents[key]
        accepted = authority.invoke('work.effect.accept-v1', {k: intent[k] for k in ('intent_id', 'revision', 'canonical_intent_digest')}, **applier)['intent']
        request = {
            **{k: accepted[k] for k in ('intent_id', 'revision', 'canonical_intent_digest')}, 'expected_revision': h.REVISION,
            'release_digest': h.pre['release_digest'], 'idempotency_key': key + '-open',
            'target': {'operation': 'push_branch', 'branch': 'fixture/' + intent['intent_id'], 'commit_sha': h.ABSORB_COMMIT}}
        opened = authority.invoke('work.effect.attempt-open-v1', request, **applier)
        sent.append(('work.effect.attempt-open-v1', request))
        consume = {'attempt_id': opened['authorization']['attempt_id'], 'authorization_digest': opened['authorization_digest'], 'idempotency_key': key + '-redeem'}
        first = dead_harness(h, authority, consume if used else None)
        if authority.name != 'online':
            # The harness dies during an outage, so nobody could have reported.
            kill(h, authority)
            h.check(f'{authority.name} authority gone while {key} is unresolved', unreachable(authority))
            authority.start()
        if used:
            sent.append(('work.effect.attempt-redeem-v1', consume))
            again = authority.invoke('work.effect.attempt-redeem-v1', consume, **applier)
            h.check(authority.name + ' use was permitted once and its retry permits nothing',
                    first['dispatch_permitted'] is True and again['dispatch_permitted'] is False and again['delivery'] == 'replay')
        states[key] = authority.invoke('work.effect.attempt-get-v1', {'attempt_id': consume['attempt_id']}, **applier)
        effects[key] = {'intent_id': intent['intent_id'], 'attempt_id': consume['attempt_id']}
        names[consume['attempt_id']] = key + '-attempt'
        names[consume['authorization_digest']] = key + '-authorization'
    h.check(authority.name + ' used stays used, unrecorded use stays merely accepted',
            (states['absorb-used']['state'], states['absorb-unrecorded']['state']) == ('redeemed', 'accepted'))
    return names, states, sent, effects


def drive(h, authority, producer, paths, expires, live=False, crash=None):
    """Send the queued requests in causal order and return the final state."""
    checkout, cli, ids = producer
    for stage, command in (('reserve', 'reserve-sync'), (None, 'sync'), ('evidence', 'evidence-sync'), ('proposal', 'proposal-sync')):
        if live and stage:
            ids[stage] = queue(h, cli, paths, stage)
        extra = ('--json',) if command == 'sync' else ()
        if crash is not None:
            operation = OPERATIONS[command]
            crash.dead.clear()
            result = subprocess.run([str(h.Path(h.PYTHON).parent / 'sprintctl'), 'authority', command, *extra], cwd=checkout, env=cli.env,
                                    capture_output=True, text=True, timeout=60)
            # The kill can outlast the client's own timeout; either way no reply.
            crash.dead.wait(timeout=30)
            h.check('authority died after committing ' + operation, crash.crashed[-1:] == [operation] and unreachable(authority))
            if stage:
                h.check(f'client does not call the lost {stage} reply a success', cli(stage + '-status')[f'pending_{stage}_request_ids'] == ids[stage])
            else:
                h.check('client does not call the lost trailer reply a success', result.returncode != 0 or json.loads(result.stdout)['uploaded_observation_count'] == 0)
            authority.start()
        cli(command, *extra)
    h.check(authority.name + ' nothing is left unresolved', pending(cli) == {stage: [] for stage in STAGES})
    before = owner_rows(h, authority)
    for command in ('reserve-sync', 'sync', 'evidence-sync', 'proposal-sync'):
        cli(command, *(('--json',) if command == 'sync' else ()))
    h.check(authority.name + ' repeating every sync changes no owner row', differences(before, owner_rows(h, authority)) == [])
    with outbox(checkout) as c:
        for stage in STAGES:
            stored = [bytes(r[0]) for r in c.execute(f'SELECT source FROM native_{stage}_request ORDER BY rowid')]
            h.check(f'{authority.name} original {stage} bytes kept', stored == [p.read_bytes() for p in paths[stage]])
        intents = {r['intent']['title']: r['intent'] for r in (json.loads(x[0]) for x in c.execute("SELECT result_json FROM native_proposal_attempt WHERE phase='confirmed'"))}
        cursor = {'trailer': c.execute('SELECT ref, commit_sha FROM release_trailer_cursor').fetchall(),
                  'stream': c.execute('SELECT next_origin_seq FROM outbox_stream').fetchall()}
    return {'absorb-used': intents['Used then lost'], 'absorb-unrecorded': intents['Use never recorded']}, cursor


def run(h):
    # Setup shared by every history: databases, applier identity, real commit.
    admin = psycopg.connect(os.environ['S4_DISPOSABLE_ADMIN_DSN'], autocommit=True)
    for name in HISTORIES + REFUSALS:
        database = sql.Identifier(f's4_absorb_{name}_disposable')
        admin.execute(sql.SQL('CREATE DATABASE {} WITH TEMPLATE s4_seed_disposable').format(database))
        admin.execute(sql.SQL('COMMENT ON DATABASE {} IS {}').format(database, sql.Literal('sprintctl:disposable-integration-test')))
        admin.execute(sql.SQL('GRANT CONNECT ON DATABASE {} TO s4_work_runtime, s4_audit_runtime, s4_knowledge_runtime').format(database))
    admin.close()
    authorities = {name: h.Authority(f's4_absorb_{name}_disposable', name) for name in HISTORIES + REFUSALS}
    original = (h.git / 'harmless.txt').read_text()
    (h.git / 'harmless.txt').write_text('absorb\n')
    h.command(['git', 'checkout', '-q', '-b', 'absorb'], cwd=h.git, env=h.git_env)
    h.command(['git', 'commit', '-qam', 'Harmless absorb change\n\nVuoro-Release: ' + h.pre['release_digest']], cwd=h.git, env=h.git_env)
    h.ABSORB_COMMIT = h.command(['git', 'rev-parse', 'HEAD'], cwd=h.git, env=h.git_env).strip()
    h.ABSORB_DIFF = h.command(['git', 'diff', h.BASE, h.ABSORB_COMMIT], cwd=h.git, env=h.git_env)

    for name in HISTORIES:
        authorities[name].start()
    online, outage, crash = (authorities[name] for name in HISTORIES)
    seeded = {name: owner_rows(h, authorities[name]) for name in HISTORIES}
    h.check('all histories start from the same rows', seeded['online'] == seeded['outage'] == seeded['crash'])
    began = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    expires, requests, paths = build_requests(h)
    tail = chain_tail(requests['evidence'])
    kill(h, outage)
    kill(h, crash)

    # Offline: author everything against a dead authority.
    producers = {}
    for authority in (outage, crash):
        checkout, cli = h.producer(authority)
        producers[authority.name] = (checkout, cli, {stage: queue(h, cli, paths, stage) for stage in STAGES})
        h.check(authority.name + ' authority unreachable during capture', unreachable(authority))
        for command in ('reserve-sync', 'evidence-sync', 'proposal-sync'):
            cli(command, expected_exit=1)
        h.check(authority.name + ' requests stay pending, never effective', pending(cli) == producers[authority.name][2])
        h.check(authority.name + ' owner rows untouched by the outage', owner_rows(h, authority) == seeded[authority.name])

    # Online: the same bytes, each sent as soon as it is authored.
    checkout, cli = h.producer(online)
    producers['online'] = (checkout, cli, {})
    states, cursors, results, attempts = {}, {}, {}, {}
    intents, cursors['online'] = drive(h, online, producers['online'], paths, expires, live=True)

    # The world moves on while two authorities are down.
    for checkout, _, _ in producers.values():
        (checkout / 'harmless.txt').write_text('changed during the outage\n')
    while dt.datetime.now(dt.timezone.utc) <= expires:
        time.sleep(1)
    h.check('both authorities are still down after the expiry', unreachable(outage) and unreachable(crash))

    all_intents = {'online': intents}
    outage.start()
    all_intents['outage'], cursors['outage'] = drive(h, outage, producers['outage'], paths, expires)
    crash.start()
    proxy = CrashProxy(h, crash)
    profile = h.Path(producers['crash'][1].env['SPRINTCTL_VUORO_PROFILE'])
    document = json.loads(profile.read_text())
    document['target']['endpoint'] = proxy.endpoint
    h.write(profile, document)
    all_intents['crash'], cursors['crash'] = drive(h, crash, producers['crash'], paths, expires, crash=proxy)
    h.check('authority crashed after each of the four commits', not proxy.remaining and len(proxy.crashed) == 4)

    raw, ended, expected_digests, derived = {}, {}, {}, {}
    for name in HISTORIES:
        authority, history_intents = authorities[name], all_intents[name]
        names = {intent['intent_id']: key + '-intent' for key, intent in history_intents.items()}
        before_effects = evaluations(h, authority, expires, tail, producers[name][0])
        attempt_names, attempts[name], sent, effects = effect_histories(h, authority, history_intents)
        names.update(attempt_names)
        results[name] = evaluations(h, authority, expires, tail, producers[name][0])
        h.check(name + ' evaluation is unmoved by an unresolved effect', differences(before_effects, results[name]) == [])
        derived[name] = derived_effects(h, authority, expires, tail, producers[name][0], effects)
        # Settle the item last: a Decision is made by its authority, never queued.
        decision = authority.invoke('work.decision.record', {'item_id': h.ITEM, 'kind': 'accept', 'rationale': 'Synthetic absorb decision', 'evidence_digests': [],
                                                             'release_digest': h.pre['release_digest']}, key='absorb-decision', editor=True)
        h.check(name + ' item settled by its Decision', decision['status'] == 'done' and not decision['replayed'])
        results[name]['after-decision'] = evaluations(h, authority, expires, tail, producers[name][0])['last-valid-instant']
        settled = derived_effects(h, authority, expires, tail, producers[name][0], effects)
        h.check(name + ' a Decision changes no derived effect state', effect_states(settled) == effect_states(derived[name]))
        raw[name] = owner_rows(h, authority)
        ended[name], expected_digests[name] = dt.datetime.now(dt.timezone.utc), expected_requests(h, requests, sent)
        arrivals = [dt.datetime.fromisoformat(r['created_at']) for r in raw[name]['evidence_item']]
        h.check(f"{name} evidence arrived {'before' if name == 'online' else 'after'} its expiry",
                max(arrivals) < expires if name == 'online' else min(arrivals) > expires)
        states[name] = effective_rows(raw[name], names)
        # Marked above, so checked here: when an authorization ends is state.
        lifetimes = [dt.datetime.fromisoformat(r['authorization_body']['expires_at']) - dt.datetime.fromisoformat(r['created_at']) for r in raw[name]['work_effect_attempt']]
        h.check(name + ' authorizations last exactly one day', [round(x.total_seconds()) for x in lifetimes] == [86400] * 2)
    report = {name: {'state': differences(states['online'], states[name]), 'evaluation': differences(results['online'], results[name]),
                     'derived effects': differences(derived['online'], derived[name]), 'cursors': differences(cursors['online'], cursors[name])} for name in ('outage', 'crash')}
    own = {name: row_errors(raw[name], seeded[name], expected_digests[name], began, ended[name]) for name in HISTORIES}
    h.write(h.PACKET / 'absorb-state.json', states)
    h.write(h.PACKET / 'absorb-evaluation.json', {'evaluate-v1': results, 'derived effects': derived})
    h.write(h.PACKET / 'absorb-differences.json', report)
    h.RECEIPTS['absorb'] = {'marked_fields': MARKERS, 'valid_until': instant(expires),
                            'histories': {name: {'rows_by_table': {table: len(found) for table, found in states[name].items()},
                                                 'evaluations': len(results[name]), 'derived_effects': {k: v['state-v1']['effects'][0]['effect_state'] for k, v in derived[name].items()}, 'false_digests_or_times': len(own[name]),
                                                 'differences_from_online': None if name == 'online' else {k: len(v) for k, v in report[name].items()}}
                                          for name in HISTORIES}}
    for line in [f'{name} {part} {line}' for name, found in report.items() for part, lines in found.items() for line in lines]:
        print('DIFF', line, flush=True)
    for name in HISTORIES:
        for line in own[name]:
            print('FALSE', name, line, flush=True)
        h.check(name + ' marked digests recompute and marked times hold', not own[name])
    for name, found in report.items():
        for part, lines in found.items():
            h.check(f'{name} and online: identical {part}', not lines)

    # The markers must hide nothing: one false value in any marked field of the
    # crash history has to be found.
    tried = {}
    for path, copied in falsified(raw['crash'], seeded['crash']):
        if not row_errors(copied, seeded['crash'], expected_digests['crash'], began, ended['crash']):
            print('MISSED', path, flush=True)
            tried[path] = False
        tried.setdefault(path, True)
    for path, caught in sorted(tried.items()):
        h.check('false value found in ' + path, caught)
    h.check('every marked field was falsified once', set(tried) == set(MARKERS))
    h.RECEIPTS['absorb']['false_values_found'] = {'fields': len(tried), 'missed': 0}

    # Equal is not enough: the shared answer must also be the right one.
    expected = {'before-validity': ['not-yet-valid'] * 3, 'last-valid-instant': ['valid'] * 3, 'expired': ['expired', 'valid', 'valid'],
                'input-changed': ['valid', 'changed', 'valid'], 'input-missing': ['valid', 'unknown', 'valid'],
                'expired-and-changed': ['expired', 'changed', 'valid']}
    for case, statuses in expected.items():
        for name in HISTORIES:
            result = results[name][case]
            h.check(f'{name} evaluation {case}', [v['status'] for v in result['evidence_validity']] == statuses and result['basis_status'] == 'current')
            h.check(f'{name} {case} asks for reconciliation and grants nothing', result['recommendation'] == 'reconcile' and result['effect_state'] == 'unknown'
                    and result['authorizes_execution'] is False and result['authenticated_execution_facts'] == []
                    and [a['authority'] for a in result['authored_assertions']] == ['authored-assertion'])
    for name in HISTORIES:
        after = results[name]['after-decision']
        h.check(name + ' a Decision does not resolve the open effects', after['effect_state'] == 'unknown' and after['authorizes_execution'] is False)
        h.check(name + ' exactly one Decision and no applied effect', [d['kind'] for d in states[name]['work_decision']] == ['accept']
                and {r['state'] for r in states[name]['work_effect_intent']} == {'accepted'})
        kill(h, authorities[name])
    refusals(h, authorities, requests, paths, expires)
    h.command(['git', 'checkout', '-q', 'main'], cwd=h.git, env=h.git_env)
    h.command(['git', 'branch', '-qD', 'absorb'], cwd=h.git, env=h.git_env)
    h.check('fixture restored for the older proof', (h.git / 'harmless.txt').read_text() == original)


def captured(h, authority, paths):
    authority.start()
    kill(h, authority)
    checkout, cli = h.producer(authority)
    ids = {stage: queue(h, cli, paths, stage) for stage in STAGES}
    authority.start()
    return checkout, cli, ids


def refused_twice(h, authority, cli, stage, ids, code):
    """Refusal must be explicit, repeatable, and leave the owner untouched."""
    before = owner_rows(h, authority)
    for _ in range(2):
        report = cli(stage + '-sync', expected_exit=1)
        codes = [a['code'] for a in report[stage + '_attempts'] if a['phase'] == 'rejected']
        h.check(f'{authority.name} {stage} refused with {code}', codes == [code])
        h.check(f'{authority.name} {stage} request kept pending', report[f'pending_{stage}_request_ids'] == ids[stage])
    h.check(f'{authority.name} {stage} refusals change no owner row', differences(before, owner_rows(h, authority)) == [])


def overwrite(checkout, request_id, source):
    """Damage or repair the outbox file below its guards; the next command restores them."""
    with outbox(checkout) as c:
        for (guard,) in c.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='native_evidence_request'").fetchall():
            c.execute(f'DROP TRIGGER {guard}')
        c.execute('UPDATE native_evidence_request SET source=? WHERE request_id=?', (source, request_id))


def refusals(h, authorities, requests, paths, expires):
    # A stored request altered during the outage is never sent.
    authority = authorities['mutation']
    checkout, cli, ids = captured(h, authority, paths)
    cli('reserve-sync')
    before = owner_rows(h, authority)
    altered = json.loads(paths['evidence'][0].read_bytes())
    altered['digest'] = 'sha256:' + 'f' * 64
    with outbox(checkout) as c:
        try:
            c.execute('UPDATE native_evidence_request SET source=? WHERE request_id=?', (json.dumps(altered).encode(), ids['evidence'][0]))
        except sqlite3.IntegrityError:
            h.check('outbox refuses to alter a stored request', True)
        else:
            raise AssertionError('stored request was writable')
        kept = c.execute('SELECT source FROM native_evidence_request WHERE request_id=?', (ids['evidence'][0],)).fetchone()[0]
    overwrite(checkout, ids['evidence'][0], json.dumps(altered).encode())
    result = subprocess.run([str(h.Path(h.PYTHON).parent / 'sprintctl'), 'authority', 'evidence-sync'], cwd=checkout, env=cli.env, capture_output=True, text=True, timeout=45)
    h.check('altered request is refused before it is sent', result.returncode != 0 and 'integrity' in result.stdout + result.stderr
            and differences(before, owner_rows(h, authority)) == [])
    overwrite(checkout, ids['evidence'][0], kept)
    cli('evidence-sync')
    # The same key with another source digest is refused by the owner itself.
    before = owner_rows(h, authority)
    refusal = authority.invoke('work.evidence.append-v1', altered, expected=409)
    h.check('owner refuses a changed digest under a used key', refusal['error']['code'] == 'idempotency-conflict' and differences(before, owner_rows(h, authority)) == [])
    # A commit that names a Release nobody issued.
    (checkout / 'harmless.txt').write_text('wrong trailer\n')
    h.command(['git', 'commit', '-qam', 'Wrong trailer\n\nVuoro-Release: ' + 'f' * 64], cwd=checkout, env=h.git_env)
    wrong = h.command(['git', 'rev-parse', 'HEAD'], cwd=checkout, env=h.git_env).strip()
    cli('sync', '--json')
    h.check('trailer naming an unknown Release is kept as an observation and linked to nothing',
            [table for table, rows in owner_rows(h, authority).items() if wrong in json.dumps(rows)] == ['ingest_record'])
    kill(h, authority)

    # The item changes before the reservation arrives: compare-and-set refuses,
    # and nothing that depended on it takes effect.
    authority = authorities['stale']
    checkout, cli, ids = captured(h, authority, paths)
    authority.invoke('work.item.edit', {'item_id': h.ITEM, 'description': 'Edited during the outage', 'expected_revision': h.REVISION.rsplit('@revise:', 1)[0]}, editor=True)
    refused_twice(h, authority, cli, 'reserve', ids, 'stale-basis')
    cli('evidence-sync')
    refused_twice(h, authority, cli, 'proposal', ids, 'effect-causal-stale-revision')
    kill(h, authority)

    # Eight producers want the head this producer queued against. One wins; the
    # queued chain is refused whole rather than re-linked.
    authority = authorities['concurrent']
    checkout, cli, ids = captured(h, authority, paths)
    cli('reserve-sync')
    barrier = threading.Barrier(8)

    def append(number):
        entry = {**copy.deepcopy(requests['evidence'][0]), 'item_id': f'competitor-{number}', 'idempotency_key': f'competitor-{number}'}
        body = {'schema_version': 'invocation/v1', 'request_id': os.urandom(16).hex(), 'repo_id': h.REPO, 'catalog_revision': authority.revision,
                'operation': 'work.evidence.append-v1', 'arguments': entry}
        with httpx.Client(base_url=authority.endpoint, verify=h.tls, trust_env=False, timeout=30, headers=dict(authority.client.headers)) as client:
            barrier.wait()
            response = client.post('/api/invoke/v1', json=body)
        return response.status_code, response.json()
    with ThreadPoolExecutor(8) as pool:
        outcomes = list(pool.map(append, range(8)))
    h.check('one of eight simultaneous appends wins the head', sorted(code for code, _ in outcomes) == [200] + [409] * 7
            and {body['error']['code'] for code, body in outcomes if code == 409} == {'evidence-chain-conflict'})
    refused_twice(h, authority, cli, 'evidence', ids, 'evidence-chain-conflict')
    h.check('concurrent chain holds only the winner', len(owner_rows(h, authority)['evidence_item']) == 1)
    kill(h, authority)


def write_result(h):
    """The short record that is kept in the repository; the packet stays private."""
    files = ('absorb-state.json', 'absorb-evaluation.json', 'absorb-differences.json')
    h.write(h.PACKET / 'absorb-result.json', {
        'schema_version': 's4-absorb-result/v1', 'status': h.RECEIPTS['status'], 'data': 'invented; disposable local databases',
        'run_at': instant(dt.datetime.now(dt.timezone.utc).replace(microsecond=0)), 'image': h.PINS['image'], 'versions': h.VERSIONS,
        'checks_passed': len(h.RECEIPTS['checks']), 'histories': h.RECEIPTS['absorb']['histories'],
        'fields_allowed_to_differ': len(MARKERS), 'false_values_found': h.RECEIPTS['absorb']['false_values_found'],
        'receipt_sha256': {name: hashlib.sha256((h.PACKET / name).read_bytes()).hexdigest() for name in files},
        'harness_sha256': h.RECEIPTS['harness_sha256']})
