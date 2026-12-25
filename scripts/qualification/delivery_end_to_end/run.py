"""Disposable end-to-end qualification of the repository delivery consumer.

One real change to this repository (a3bc19b, on its real parent) goes through the
supported `agentops repository-delivery` command against released owners over TLS:
Work and Workspace (PostgreSQL), Sovite 0.1.33 (PostgreSQL) and a canonical Git
remote whose main refuses direct pushes. A worker is stopped half way, a successor
controller takes over, and an auditor rebuilds the result from the owners.

NOT production acceptance. The worker is a script, not a model or a VM; the
reviewer is a script; every identity, credential and host exists only for this run.

Runs as root inside a throwaway container only, because the consumer's Git ignores
every trust setting except the system CA bundle. See docs/runbooks/repository-delivery-consumer.md.
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import psycopg
from vuoro_client import AsyncVuoroClient
from vuoro_client.profile import load_profile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
FIX = 'a3bc19b3231c9f64da1967345fb2e4f29bf56f6b'
SOURCE = 'scripts/repository_delivery.py'
SUITE = 'scripts/tests/test_repository_delivery.py'
GOAL = ('Canonical integration is observed with a Git command that inherits the ambient environment, so a foreign '
        'GIT_DIR can make an unlanded candidate look landed. Observe ancestry through the sanitized Git environment '
        'and refuse any result other than ancestor or not ancestor.')
ENVIRONMENT, REPOSITORY, CALLER = 'disposable-delivery', 'agentops', 'cloud-codex'
WORK_LEASE_SECONDS = 30  # the released owner's minimum
READ = ['work:read', 'work.effect.get', 'work.effect.list-proposed', 'work.effect.list-accepted']
CONTROL = [*READ, 'work:evidence', 'work:claim', 'work.effect.propose', 'work.effect.mark-applied', 'knowledge:read', 'knowledge:contribute']


class Failed(Exception): pass


def expect(value, reason):
    if not value: raise Failed(reason)


def run(*command, **kwargs):
    result = subprocess.run([str(part) for part in command], capture_output=True, text=True, **kwargs)
    expect(result.returncode == 0, f'{command[0]} {command[1] if len(command) > 1 else ""}: {result.stdout[-800:]}{result.stderr[-1500:]}')
    return result.stdout.strip()


def private(path, value):
    path.write_text(value if isinstance(value, str) else json.dumps(value)); path.chmod(0o600)
    return path


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0)); return probe.getsockname()[1]


def until(check, seconds, reason, pause=0.3):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value: return value
        time.sleep(pause)
    raise Failed('timed out: ' + reason)


class Qualification:
    def __init__(self, options):
        self.options, self.root = options, Path(options.root)
        self.children, self.steps = {}, []
        self.ports = {'work':free_port(), 'execution':free_port(), 'git':free_port()}
        self.url = {name:f'https://localhost:{port}' for name, port in self.ports.items()}

    def passed(self, step, **facts):
        self.steps.append({'step':step, **facts}); print('PASS', step, json.dumps(facts), flush=True)

    # -- disposable environment ------------------------------------------------

    def trust(self):
        root = self.root
        run('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=disposable delivery CA',
            '-keyout', root/'ca.key', '-out', root/'ca.crt')
        run('openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=localhost', '-keyout', root/'host.key', '-out', root/'host.csr')
        (root/'san').write_text('subjectAltName=DNS:localhost\n')
        run('openssl', 'x509', '-req', '-days', '1', '-in', root/'host.csr', '-CA', root/'ca.crt', '-CAkey', root/'ca.key',
            '-CAcreateserial', '-extfile', root/'san', '-out', root/'host.crt')
        shutil.copy(root/'ca.crt', '/usr/local/share/ca-certificates/disposable-delivery.crt')
        run('update-ca-certificates')
        os.environ['SSL_CERT_FILE'] = '/etc/ssl/certs/ca-certificates.crt'

    def spawn(self, name, *command, **environment):
        log = (self.root/(name+'.log')).open('w')
        self.children[name] = subprocess.Popen([str(part) for part in command], stdout=log, stderr=log, env={**os.environ, **environment})
        return self.children[name]

    def log(self, name): return (self.root/(name+'.log')).read_text()[-3000:]

    def ready(self, name, url):
        def check():
            expect(self.children[name].poll() is None, name + ' exited: ' + self.log(name))
            try: return httpx.get(url).status_code < 500
            except httpx.HTTPError: return False
        until(check, 60, name + ' did not start')

    def execution(self, *arguments):
        return run(self.options.execution_python, HERE/'execution_host.py', arguments[0], self.root, *arguments[1:])

    def start(self):
        root = self.root
        with psycopg.connect(self.options.dsn+'/postgres', autocommit=True) as connection:
            for database in ('delivery_work', 'delivery_workspace', 'delivery_execution'):
                connection.execute(f'CREATE DATABASE {database}')
        with psycopg.connect(self.options.dsn+'/delivery_execution', autocommit=True) as connection:
            connection.execute('CREATE SCHEMA execution')
        self.trust()
        self.base = run('git', '-C', self.options.history, 'rev-parse', FIX+'^')
        canonical = root/'git'/'canonical.git'; canonical.parent.mkdir()
        run('git', 'init', '-q', '--bare', '-b', 'main', canonical)
        run('git', '-C', canonical, 'fetch', '-q', self.options.history, self.base+':refs/heads/main')
        run('git', '-C', canonical, 'config', 'http.receivepack', 'true')
        run('git', '-C', canonical, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
        hook = canonical/'hooks'/'pre-receive'
        hook.write_text('#!/bin/sh\nwhile read old new ref; do case "$ref" in refs/heads/dispatch/publish-*) ;; '
                        '*) echo "$ref is protected" >&2; exit 1;; esac; done\n'); hook.chmod(0o755)
        self.canonical, self.remote = canonical, self.url['git'] + '/canonical.git'
        for name, commit, path in (('change.patch', None, SOURCE), ('suite.py', FIX, SUITE)):
            text = (run('git', '-C', self.options.history, 'show', f'{commit}:{path}') if commit
                    else run('git', '-C', self.options.history, 'diff', self.base, FIX, '--', path))
            (root/name).write_text(text+'\n')
        for name in ('check', 'review'):
            driver = root/('trusted-'+name)
            driver.write_text((HERE/f'trusted_{name}.py').read_text().replace('@PYTHON@', '/usr/local/bin/python3')
                              .replace('@SUITE@', str(root/'suite.py')))
            driver.chmod(0o700)
        people = {name:{'token':name+'-'+os.urandom(24).hex(), 'principal_id':f'test:{name}:0', 'authorities':authorities, 'grant_id':grant}
                  for name, authorities, grant in (
                      ('controller-one', CONTROL, 'grant-one'), ('controller-two', CONTROL, 'grant-two'),
                      ('operator', [*READ, 'work.effect.accept', 'knowledge:read', 'knowledge:contribute', 'knowledge:review', 'knowledge:admin', 'knowledge:human'], None),
                      ('producer', ['knowledge:read', 'knowledge:contribute'], None),
                      ('auditor', ['work:read', 'knowledge:read', 'knowledge:contribute'], None))}
        self.caller_token, self.operator_token = os.urandom(24).hex(), os.urandom(24).hex()
        self.config = {'goal':GOAL, 'mode':self.options.mode, 'repo_id':REPOSITORY, 'environment':ENVIRONMENT, 'ports':self.ports,
            'cert':str(root/'host.crt'), 'key':str(root/'host.key'), 'identities':people, 'caller':CALLER, 'packet_workspace':'workspace-1',
            'work_dsn':self.options.dsn+'/delivery_work', 'workspace_dsn':self.options.dsn+'/delivery_workspace'}
        private(root/'config.json', self.config)
        self.profiles = {name:self.profile(name, name) for name in people}
        self.spawn('git', '/usr/local/bin/python3', HERE/'git_host.py', canonical.parent, self.ports['git'], root/'host.crt', root/'host.key')
        self.ready('git', self.remote+'/info/refs?service=git-upload-pack')
        self.spawn('work', self.options.owners_python, HERE/'work_host.py', root, SPRINTCTL_LEASE_TTL_SECONDS=str(WORK_LEASE_SECONDS))
        self.ready('work', self.url['work']+'/')
        self.item = json.loads((root/'work.json').read_text())['item_id']
        self.workspace = self.owner('operator', 'knowledge.workspace.create-v1', {'name':'Delivery candidates'}, key='workspace-create-001')['workspace_id']
        for name in ('controller-one', 'controller-two', 'producer', 'auditor'):
            self.owner('operator', 'knowledge.member.set-v1', {'workspace_id':self.workspace, 'principal_id':f'test:{name}:0', 'role':'contributor'}, key='member-set-'+name)
        self.start_execution()

    def profile(self, path, person, directory=None):
        directory = directory or self.root/'profiles'; directory.mkdir(mode=0o700, exist_ok=True)
        credential = private(directory/(path+'.token'), self.config['identities'][person]['token'])
        return private(directory/(path+'.json'), {'schema_version':'vuoro-client-profile/v1', 'id':path, 'revision':1,
            'source_environment_id':ENVIRONMENT, 'target':{'environment_id':ENVIRONMENT, 'environment_class':'development', 'endpoint':self.url['work']},
            'credential_ref':'file:'+str(credential), 'required_authorities':['work:read'], 'production_endpoint_denied':True})

    def start_execution(self):
        root = self.root; destination = 'workspace-'+self.workspace
        later = lambda hours: (datetime.now(timezone.utc)+timedelta(hours=hours)).isoformat()
        procedure = lambda name: {'owner':'work-owner', 'resource_id':name, 'revision':'r1', 'content_digest':'sha256:'+hashlib.sha256(name.encode()).hexdigest()}
        copy = json.loads(run(self.options.execution_python, '-c',
            'import json;from sovite.repository_recovery_release import PROCEDURE_REF;print(json.dumps(PROCEDURE_REF))'))
        contracts = [
            {'id':'candidate-export', 'source_class':'C3', 'output_class':'C3', 'destinations':[destination], 'approvers':['operator', CALLER], 'procedure_ref':procedure('candidate-review')},
            {'id':'recovery-copy', 'source_class':'C3', 'output_class':'C3', 'destinations':[destination], 'approvers':[CALLER], 'procedure_ref':copy}]
        agent = {'id':'delivery', 'name':'Delivery', 'description':'Deterministic disposable delivery.', 'harness':'scripted', 'model':'scripted', 'tools':[],
                 'instructions':'Apply the recorded change.', 'max_steps':1, 'version':'1.0.0'}
        bundle = {'apiVersion':'sovite.platform/v1alpha1', 'kind':'PlatformBundle', 'mode':'development', 'default_profile':'local',
            'metadata':{'name':'disposable-delivery', 'display_name':'Disposable delivery', 'description':'Throwaway qualification.', 'version':'0.1.0'},
            'data_classes':[{'id':f'C{i}', 'name':f'C{i}', 'rank':i} for i in range(4)],
            'destinations':[{'id':'private-runtime', 'name':'Runtime', 'kind':'local', 'clearance':'C3', 'allowed_hosts':['localhost']},
                {'id':'private-state', 'name':'State', 'kind':'local', 'clearance':'C3'}, {'id':'operations', 'name':'Events', 'kind':'local', 'clearance':'C1'},
                {'id':destination, 'name':'Workspace', 'kind':'local', 'boundary':'private', 'clearance':'C3', 'allowed_hosts':['localhost']}],
            'models':[{'id':'scripted', 'name':'Scripted', 'description':'No inference.', 'adapter':'demo', 'model':'none', 'destination':'private-runtime', 'parameters':{}}],
            'harnesses':[{'id':'scripted', 'name':'Scripted', 'kind':'demo', 'version':'0.1.0', 'capabilities':['bounded-result']}],
            'tools':[], 'agents':[agent],
            'compute':[{'id':'local', 'name':'Local', 'kind':'local', 'destination':'private-runtime', 'profile':{'replicas':1, 'cpu':'1', 'memory':'512Mi'}}],
            'grants':[{'id':'delivery', 'name':'Delivery', 'agent':'delivery', 'callers':[CALLER], 'input_class':'C3', 'output_class':'C3', 'compute':'local',
                'state_destination':'private-state', 'telemetry_destination':'operations', 'telemetry_class':'C1', 'receipt_class':'C1', 'caller_clearance':'C1',
                'return_contract':'reference', 'enabled':True, 'on_outage':'queue', 'max_attempts':3, 'timeout_seconds':300}],
            'profiles':[{'id':'local', 'name':'Local', 'description':'Disposable.', 'components':['control', 'worker', 'database']}], 'output_contracts':contracts}
        self.contracts = {row['id']:row for row in contracts}
        qualification = {'qualification_ref':'disposable-scripted-driver', 'qualification_sha256':hashlib.sha256((HERE/'execution_host.py').read_bytes()).hexdigest(),
                         'qualification_expires_at':later(3)}
        profile = {'schema_version':'sovite-repository-execution-profile/v1', 'mode':'mutable-native', 'executor_id':'scripted-delivery', 'publication_revision':'r1',
                   **qualification, **{key:True for key in ('per_attempt_isolation', 'credential_containment', 'exact_binding', 'durable_checkpoint_and_candidate',
                                                            'predecessor_reconciliation', 'bounded_usage')}}
        (root/'bundle.yaml').write_text(json.dumps(bundle))
        self.config['execution_settings'] = {'database_url':self.options.dsn.replace('postgresql://', 'postgresql+psycopg://')+'/delivery_execution',
            'database_schema':'execution', 'bundle_path':str(root/'bundle.yaml'), 'artifact_path':str(root/'artifacts'), 'operator_token':self.operator_token,
            'caller_tokens':{CALLER:self.caller_token}, 'public_origin':self.url['execution'], 'require_qualification':False,
            'lease_seconds':6, 'poll_seconds':0.3, 'repository_runtime_config':str(root/'runtime.json')}
        private(root/'config.json', self.config)
        generation = self.execution('init').splitlines()[-1]
        run('git', 'clone', '-q', '--bare', self.canonical, root/'mirror.git')
        binding = {'binding_id':'delivery-binding', 'workspace_id':'workspace-1', 'repository_id':REPOSITORY, 'principal_id':CALLER, 'mirror_root':str(root/'mirror.git'),
            'base_sha':self.base, 'allowed_areas':[SOURCE], 'grant_id':'delivery', 'input_class':'C3', 'generation':generation, 'executor_id':'scripted-delivery',
            'publication_revision':'r1', 'max_cost_usd':1.0, 'max_concurrency':1, 'latest_deadline':later(2), **qualification}
        private(root/'runtime.json', {'schema_version':'sovite-repository-runtime/v1', 'state_root':str(root/'execution-state'), 'bindings':[binding],
            'driver':{'profile':profile}, 'retention':{'root':str(root/'publications'), 'profile_path':str(self.profiles['producer']),
                'credential_file':str(self.root/'profiles'/'producer.token'),
                'target':{'endpoint':self.url['work'], 'workspace_id':self.workspace, 'destination':destination, 'allowed_classes':['C3']}}})
        self.spawn('execution', self.options.execution_python, HERE/'execution_host.py', 'serve', root)
        self.ready('execution', self.url['execution']+'/health/ready')
        self.packet = {'schema_version':'portable-work/v1', 'workspace_id':'workspace-1', 'repository_id':REPOSITORY, 'executor_id':'scripted-delivery',
                       'base_sha':self.base, 'goal':GOAL, 'max_cost_usd':1.0, 'deadline':later(1), 'concurrency':1}

    # -- owners and the supported command --------------------------------------

    def owner(self, person, operation, arguments, key=None, refused=None):
        async def call():
            async with AsyncVuoroClient(load_profile(self.profiles[person]), lambda ref: Path(ref[5:]).read_text()) as client:
                return await client.invoke(operation, arguments, repo_id=REPOSITORY if operation.startswith('work.') else None,
                                           **({'idempotency_key':key} if key else {}))
        try: result = asyncio.run(call())
        except Exception as exc:
            code = getattr(exc, 'code', None)
            if refused is not None and code == refused: return code
            raise Failed(f'{operation} as {person}: {code} {exc}') from None
        expect(refused is None, f'{operation} as {person} was accepted, expected {refused}')
        return result

    def execution_api(self, method, path, token=None, **kwargs):
        reply = httpx.request(method, self.url['execution']+path, headers={'Authorization':'Bearer '+(token or self.caller_token)}, timeout=30, **kwargs)
        expect(reply.status_code < 300, f'{path}: {reply.status_code} {reply.text[:500]}')
        return reply.json()

    def deliver(self, spec, *arguments, state=None, refused=None):
        """One tick of the supported caller entrypoint."""
        result = subprocess.run([str(REPO/'bin'/'agentops'), 'repository-delivery', '--spec', str(spec), '--state', str(state or self.root/'state'),
                                 *arguments], capture_output=True, text=True)
        if refused is not None:
            expect(result.returncode == 1, 'expected a refusal: ' + result.stdout)
            reason = json.loads(result.stderr.strip().splitlines()[-1])['reason']
            expect(reason == refused, f'refused with {reason}, expected {refused}')
            return reason
        expect(result.returncode == 0, 'delivery: ' + result.stdout[-500:] + result.stderr[-1500:])
        return json.loads(result.stdout.strip().splitlines()[-1])

    def bind(self, person, predecessor=None):
        arguments = {'harness_id':'codex', 'harness_build':'disposable', 'model_id':'none', 'recipe_id':'disposable-delivery',
                     'observed_profile':{'instruction_digest':'sha256:'+'a'*64, 'skill_digests':[]}, 'idempotency_key':'register-'+person}
        if predecessor: arguments['predecessor_run_id'] = predecessor
        run_id = self.owner(person, 'work.run.register-v1', arguments)['run']['run_id']
        claim = {'item_id':self.item, 'run_id':run_id, 'idempotency_key':'claim-'+person}
        if predecessor:
            self.owner(person, 'work.lease.acquire-v1', claim, refused='lease-held')
            self.passed('live predecessor lease blocks a takeover', refusal='lease-held')
            time.sleep(WORK_LEASE_SECONDS+2); claim['idempotency_key'] += '-after-expiry'
        lease = self.owner(person, 'work.lease.acquire-v1', claim)['lease']
        basis = self.owner(person, 'work.run.continuation-delta-v1', {'run_id':run_id, 'item_id':self.item})['delta']['current']
        return {'run_id':run_id, 'grant_id':self.config['identities'][person]['grant_id'], 'lease_id':lease['lease_id'], 'basis':basis}

    def spec(self, name, binding, directory=None, **changes):
        root = self.root; record = json.loads((REPO/'environment-record'/'devbox-vm.vuoro-shared.json').read_text())
        environment = private(root/'environment.json', record)
        # One profile path for the controller host; a successor holds its own credential there.
        directory = directory or root/'controller'
        profile = self.profile('controller', binding.pop('person'), directory) if 'person' in binding else directory/'controller.json'
        driver = lambda kind: {'path':str(root/('trusted-'+kind)), 'sha256':hashlib.sha256((root/('trusted-'+kind)).read_bytes()).hexdigest(), 'timeout_seconds':120}
        value = {'schema_version':'agentops-repository-delivery/v1', 'repo_id':REPOSITORY, 'item_id':self.item, 'packet':self.packet, 'repository_id':REPOSITORY,
            'canonical_url':self.remote, 'allowed_areas':[SOURCE], 'sovite_endpoint':self.url['execution'], 'sovite_principal':CALLER,
            'sovite_credential_ref':'file:'+str(private(root/'caller.token', self.caller_token)), 'work_profile':str(profile), 'workspace_profile':str(profile),
            'workspace_endpoint':self.url['work'], 'workspace_id':self.workspace, 'workspace_destination':'workspace-'+self.workspace, 'allowed_classes':['C3'],
            'acceptance':{'qualification_ref':'disposable-scripted-drivers', 'expires_at':'2099-01-01T00:00:00Z', 'allowed_classes':['C3'],
                          'check':driver('check'), 'review':driver('review')},
            'authority_environment':str(environment), 'publication_attempt_id':None, 'max_repairs':0, **binding, **changes}
        return private(root/(name+'.json'), value)

    # -- scenario ---------------------------------------------------------------

    def interrupted(self):
        first = self.bind('controller-one'); self.first = first
        self.first_spec = self.spec('spec-one', {**first, 'person':'controller-one'})
        worker = self.spawn('worker-one', self.options.execution_python, HERE/'execution_host.py', 'worker', self.root)
        self.deliver(self.first_spec); state = self.deliver(self.first_spec)
        expect(state['state'] == 'RUNNING' and state['execution_id'], 'not submitted: ' + str(state))
        self.lost = state['execution_id']
        until(lambda: (self.root/'interrupted').exists() or expect(worker.poll() is None, self.log('worker-one')), 40, 'worker did not reach the driver')
        worker.send_signal(signal.SIGSTOP)
        self.passed('worker stopped after mutating the worktree', work_run_id=first['run_id'], execution_id=self.lost)
        self.spawn('worker-two', self.options.execution_python, HERE/'execution_host.py', 'worker', self.root)
        state = until(lambda: (lambda s: s['state'] == 'BLOCKED' and s)(self.deliver(self.first_spec)), 60, 'interruption was not observed', 1)
        expect(state['cause'] == 'execution-failed-or-uncertain', str(state))
        record = json.loads(self.execution('record', self.lost)); attempts = record['run']['attempts']
        expect(record['status'] == 'blocked' and record['error_code'] == 'execution_uncertain' and len(attempts) == 1, str(record)[:800])
        self.passed('owner holds the lost attempt as uncertain and does not replay it', attempts=len(attempts))
        # The paused worker wakes up, finishes its work and tries to report it.
        (self.root/'resume').write_text('')
        worker.send_signal(signal.SIGCONT)
        worktrees = lambda: [p for p in (self.root/'execution-state').rglob('.git') if self.committed(p.parent)]
        until(worktrees, 30, 'the stale worker never finished its commit'); time.sleep(3)
        after = json.loads(self.execution('record', self.lost))
        changed = {key:(record[key], after[key]) for key in record if record[key] != after[key]}
        expect(not changed, 'a stale worker changed owner state: ' + json.dumps(changed)[:3000])
        worker.kill(); worker.wait()
        self.passed('stale worker finished its commit but could not report it', owner_record='unchanged')
        policy = private(self.root/'recovery.json', {'schema_version':'agentops-repository-recovery/v1', 'contract_id':'recovery-copy',
            'destination_id':'workspace-'+self.workspace, 'owner_contract':self.owner_contract()})
        attempt = attempts[0]['id']
        recovered = self.deliver(self.first_spec, '--recovery-policy', str(policy), '--attempt-id', attempt)
        expect(recovered['state'] == 'recovery-retained' and not recovered['publication_eligible'], str(recovered))
        self.passed('interrupted work retained, not publishable', outcome=recovered['outcome'], sha256=recovered['receipt']['sha256'])

    def committed(self, worktree):
        head = subprocess.run(['git', '-C', str(worktree), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        return head and head != self.base

    def owner_contract(self):
        source = run(self.options.execution_python, '-c', 'from importlib import resources;from sovite.repository_repair_contract import runtime as r;'
                     'print(resources.files(r.PACKAGE).joinpath("data"));print(r.INTEGRITY)').splitlines()
        target = self.root/'owner-contract'
        if not target.exists(): shutil.copytree(source[0], target); target.chmod(0o700)
        return {'root':str(target), 'integrity_sha256':source[1],
                'source_ref':'https://github.com/bayleafwalker/sovite/blob/99ff0f2d1503971ab7cec36e1f9f7dd4f89a757e/docs/contracts/repository-repair-v1.provenance.json'}

    def continued(self):
        # A lost controller host still holds a copy of the state and its own credential.
        shutil.copytree(self.root/'state', self.root/'stale-host')
        second = self.bind('controller-two', self.first['run_id']); self.second = second
        spec = self.spec('spec-two', {**second, 'person':'controller-two'}); self.second_spec = spec
        self.deliver(spec, refused='profile-changed-requires-new-continuation')
        self.deliver(spec, '--predecessor', self.first['run_id'], '--reexecute-after', 'job-that-was-never-run', refused='reexecution-predecessor-mismatch')
        state = self.deliver(spec, '--reexecute-after', self.lost)
        state = self.deliver(spec, '--reexecute-after', self.lost)  # repeating a lost reply changes nothing
        expect(state['state'] == 'RUNNING' and state['execution_id'] not in (None, self.lost), str(state))
        self.current_execution = state['execution_id']
        runs = self.execution_api('GET', '/api/repository-runs/v1/runs', params={'workspace_id':'workspace-1', 'limit':100})['runs']
        expect(sorted(r['id'] for r in runs) == sorted([self.lost, self.current_execution]), 'unexpected executions')
        self.passed('successor reconciled the lost run and started one new execution', work_run_id=second['run_id'], execution_id=self.current_execution)
        self.deliver(self.first_spec, refused='profile-changed-requires-new-continuation')
        # The other host runs the unchanged first spec with the first controller's credential.
        self.profile('controller', 'controller-one', self.root/'controller')
        try: refused = self.deliver(self.first_spec, state=self.root/'stale-host')
        finally: self.profile('controller', 'controller-two', self.root/'controller')
        expect(refused['state'] == 'BLOCKED' and refused['cause'] in ('stale-work-run', 'stale-work-lease'), str(refused))
        self.owner('controller-one', 'work.lease.heartbeat-v1', {'lease_id':self.first['lease_id'], 'run_id':self.first['run_id']}, refused='claim-superseded')
        expect(self.run_state(self.current_execution) in ('queued', 'running', 'completed'), 'a stale controller reached the new execution')
        self.passed('stale controller refused locally and by the work owner', local='profile-changed-requires-new-continuation', other_host=refused['cause'], lease='claim-superseded')

    def run_state(self, run_id):
        return self.execution_api('GET', '/api/repository-runs/v1/runs/'+run_id, params={'workspace_id':'workspace-1'})['run']['state']

    def retained(self):
        until(lambda: self.run_state(self.current_execution) == 'completed', 60, 'second execution did not complete')
        job = self.execution_api('GET', '/api/repository-runs/v1/runs/'+self.current_execution, params={'workspace_id':'workspace-1'})['run']
        attempt = job['attempts'][-1]['id']
        expect(self.deliver(self.second_spec)['cause'] == 'candidate-retention-pending', 'candidate used before its release')
        review = json.loads(self.execution('candidate', self.current_execution, attempt))
        contract = self.contracts['candidate-export']
        revision = 'sha256:'+hashlib.sha256(json.dumps(contract, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
        body = {'source_job_id':self.current_execution, 'source_digest':review['source_digest'], 'contract_id':'candidate-export',
                'expected_contract_revision':revision, 'expected_generation':review['generation'], 'content':review['content'],
                'evidence_refs':[contract['procedure_ref']]}
        release = self.execution_api('POST', '/api/output-releases', token=self.operator_token, json=body)['release_id']
        receipt = self.execution_api('POST', f'/api/repository-runs/v1/runs/{self.current_execution}/candidate-retention',
                                     json={'workspace_id':'workspace-1', 'attempt_id':attempt, 'release_id':release})['receipt']
        self.passed('candidate released and retained outside the worker', sha256=receipt['sha256'])
        # The worker and everything it wrote are gone before anyone verifies the candidate.
        self.children['worker-two'].terminate(); self.children['worker-two'].wait()
        shutil.rmtree(self.root/'execution-state')

    def published(self):
        until(lambda: self.deliver(self.second_spec)['state'] in ('REVIEWED', 'BLOCKED', 'MERGING'), 180, 'candidate was not reviewed', 0)
        state = self.controller_task(); expect(state['state'] == 'REVIEWED', str(state)[:800])
        self.candidate = state['worker_commit']
        self.passed('clean check and separate review passed on the retained candidate', candidate=self.candidate,
                    check=state['check']['exit_code'], review=state['review']['exit_code'])
        self.deliver(self.second_spec)
        self.deliver(self.second_spec, refused='publication-attempt-required')
        proposal = self.owner('controller-two', 'work.effect.propose-v1', {'run_id':self.second['run_id'], 'item_id':self.item, 'repository':REPOSITORY,
            'base_commit':self.base, 'title':'Sanitize canonical ancestry observations', 'rationale':GOAL,
            'unified_diff':run('git', '-C', self.root/'state'/'candidate', 'diff', self.base, self.candidate)+'\n', 'idempotency_key':'propose-delivery-1'})['intent']
        exact = {key:proposal[key] for key in ('intent_id', 'revision', 'canonical_intent_digest')}
        self.owner('operator', 'work.effect.accept-v1', exact)
        basis = self.second['basis']; branch = 'dispatch/publish-delivery/'+proposal['intent_id']
        release = self.owner('controller-two', 'work.read.release', {'item_id':self.item})['release']
        opened = self.owner('controller-two', 'work.effect.attempt-open-v1', {**exact, 'expected_revision':release['item_revision'],
            'release_digest':basis['current_release_digest'], 'target':{'operation':'push_branch', 'branch':branch, 'commit_sha':self.candidate},
            'idempotency_key':'open-delivery-1'})
        attempt = opened['authorization']['attempt_id']
        self.second_spec = self.spec('spec-two', dict(self.second), publication_attempt_id=attempt)
        self.deliver(self.second_spec, refused='publication-authority-refused')
        self.owner('controller-two', 'work.effect.attempt-redeem-v1', {'attempt_id':attempt, 'authorization_digest':opened['authorization_digest'], 'idempotency_key':'redeem-delivery-1'})
        state = self.deliver(self.second_spec)
        expect(state['state'] == 'MERGING' and not state['outcome'], 'settled before landing: ' + str(state))
        expect(run('git', '-C', self.canonical, 'rev-parse', branch) == self.candidate and run('git', '-C', self.canonical, 'rev-parse', 'main') == self.base,
               'publication went somewhere else')
        self.passed('exact candidate published on its authorized branch; nothing settled while main lacks it', branch=branch)
        self.branch = branch

    def controller_task(self):
        import sqlite3
        with sqlite3.connect(self.root/'state'/'scheduler'/'state.sqlite3') as database:
            return json.loads(database.execute("SELECT body FROM tasks WHERE id='delivery'").fetchone()[0])

    def settled(self):
        # The repository owner lands it with its own access, as a reviewed merge commit.
        tree = run('git', '-C', self.canonical, 'rev-parse', self.candidate+'^{tree}')
        merge = run('git', '-C', self.canonical, '-c', 'user.name=Repository owner', '-c', 'user.email=owner@example.invalid',
                    'commit-tree', tree, '-p', self.base, '-p', self.candidate, '-m', 'Merge verified delivery')
        run('git', '-C', self.canonical, 'update-ref', 'refs/heads/main', merge, self.base)
        self.deliver(self.second_spec)
        state = self.deliver(self.second_spec)
        expect(state['state'] == 'MERGED' and state['outcome']['settled'], str(state))
        expect(self.deliver(self.second_spec)['state'] == 'MERGED', 'terminal state is not stable')
        self.passed('landed on canonical main and accepted on the current basis', canonical_main=merge, decision_id=state['outcome']['decision']['id'])
        shutil.move(self.root/'state', self.root/'unavailable-controller-state')
        result = subprocess.run([self.options.execution_python, str(HERE/'reconstruct.py'), str(self.profiles['auditor']), REPOSITORY, str(self.item), self.remote,
                                 str(self.root/'trusted-check')], capture_output=True, text=True)
        expect(result.returncode == 0, result.stdout + result.stderr[-1500:])
        rebuilt = json.loads(result.stdout)
        expect(rebuilt['candidate'] == self.candidate and rebuilt['canonical_main'] == merge and rebuilt['work_run_id'] == self.second['run_id']
               and [row['execution_id'] for row in rebuilt['predecessor_executions']] == [self.lost]
               and rebuilt['predecessor_executions'][0]['work_run_id'] == self.first['run_id'], str(rebuilt))
        self.passed('auditor rebuilt the same candidate from the owners alone', **rebuilt)

    def stop(self):
        for child in self.children.values():
            if child.poll() is None: child.kill(); child.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dsn', required=True, help='postgresql://USER:PASSWORD@HOST:PORT of a disposable server, without a database')
    parser.add_argument('--history', required=True, help='Git repository containing the agentops history')
    parser.add_argument('--owners-python', required=True)
    parser.add_argument('--execution-python', required=True)
    parser.add_argument('--root', default='/tmp/delivery-end-to-end')
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--keep', action='store_true', help='keep the root directory, which holds the run\'s keys and tokens')
    options = parser.parse_args(); options.mode = 'interrupt'
    if os.environ.get('DISPOSABLE_CONTAINER') != '1' or os.getuid() != 0:
        parser.error('run only as root in a throwaway container with DISPOSABLE_CONTAINER=1: this changes the system CA bundle')
    if options.receipt and options.receipt.resolve().is_relative_to(Path(options.root).resolve()):
        parser.error('--receipt must be outside --root, which is removed after the run')
    # A stopped container sends SIGTERM: leave through the cleanup below.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    Path(options.root).mkdir(mode=0o700)
    qualification = Qualification(options); failure = None
    try:
        for stage in (qualification.start, qualification.interrupted, qualification.continued, qualification.retained,
                      qualification.published, qualification.settled): stage()
    except Failed as exc:
        failure = str(exc); print('FAIL', failure, file=sys.stderr)
        for name in qualification.children: print('---', name, qualification.log(name), file=sys.stderr)
    finally:
        qualification.stop()
        if not options.keep: shutil.rmtree(options.root)
    receipt = {'schema_version':'agentops-disposable-delivery/v1', 'classification':'disposable-qualification', 'production_acceptance':False,
        'substituted':['native VM driver and model: deterministic script', 'independent reviewer: deterministic script', 'operator and repository owner: this harness'],
        'consumer_commit':os.environ.get('CONSUMER_COMMIT'), 'task_commit':FIX,
        'owners':[line for name in ('owners', 'execution') for line in (HERE/f'requirements-{name}.txt').read_text().splitlines() if line and line[0] != '#'],
        'passed':qualification.steps, 'failure':failure}
    if options.receipt: options.receipt.write_text(json.dumps(receipt, indent=1)+'\n')
    return 1 if failure else 0


if __name__ == '__main__': raise SystemExit(main())
