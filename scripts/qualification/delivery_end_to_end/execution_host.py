"""Disposable host for the released execution owner.

Everything except the built-in native VM driver is the released composition:
API, PostgreSQL owner state, leases and fences, retention and output release.
The VM driver is replaced by a deterministic script. No model is called.
"""
import asyncio
import base64
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from sovite import repository_runtime
from sovite.repository_recovery import outcome_for
from sovite.repository_sessions import _canonical_json
from sovite.service import Platform
from sovite.settings import Settings
from sovite.worker import Worker

command, root = sys.argv[1], Path(sys.argv[2])
config = json.loads((root/'config.json').read_text())


class ScriptedDriver:
    """Apply the recorded change; in `interrupt` mode stop responding half way."""
    def __init__(self, profile): self.profile = profile
    def execution_profile(self): return dict(self.profile)

    async def __call__(self, worktree, goal, deadline, budget, authorization_check):
        if goal != config['goal']: raise ValueError('goal changed')
        authorization_check()
        subprocess.run(['git', 'apply', str(root/'change.patch')], cwd=worktree, check=True)
        if config['mode'] == 'interrupt' and not (root/'interrupted').exists():
            # Mutation has happened, no candidate is committed. The harness now
            # stops this process. When resumed it carries on as if nothing had.
            (root/'interrupted').write_text('driver holds an uncommitted mutation')
            while not (root/'resume').exists(): await asyncio.sleep(0.05)
        subprocess.run(['git', '-c', 'user.name=Disposable worker', '-c', 'user.email=worker@example.invalid',
                        'commit', '-qam', 'fix(delivery): sanitize canonical ancestry observations'], cwd=worktree, check=True)

    async def recover_attempt(self, *, job, packet, worktree, authorization_check):
        """Capture what an interrupted attempt left, as the VM driver's export would."""
        authorization_check()
        git = lambda *args: subprocess.run(['git', '-C', str(worktree), *args], check=True, capture_output=True).stdout
        tip = git('rev-parse', 'HEAD').decode().strip()
        with tempfile.TemporaryDirectory() as temporary:
            clone = Path(temporary)/'clone'
            subprocess.run(['git', 'clone', '-q', '--no-checkout', str(worktree), str(clone)], check=True)
            subprocess.run(['git', '-C', str(clone), 'update-ref', 'refs/heads/candidate', tip], check=True)
            subprocess.run(['git', '-C', str(clone), 'bundle', 'create', '-q', str(clone/'out.bundle'),
                            'refs/heads/candidate', '^'+packet.base_sha], check=True)
            bundle = (clone/'out.bundle').read_bytes()
        patch = git('diff', '--no-ext-diff', '--no-textconv', '--binary', '--no-renames', packet.base_sha, tip, '--')
        sha = lambda raw: hashlib.sha256(raw).hexdigest()
        common = {'workspace_id':packet.workspace_id, 'repository_id':packet.repository_id, 'base_sha':packet.base_sha, 'tip_sha':tip,
                  'attempt_id':packet.attempt_id, 'patch_sha256':sha(patch), 'publication_eligible':False, 'repair_eligible':False}
        projection = {**common, 'job_id':job.id, 'generation':packet.generation, 'packet_sha256':sha(_canonical_json(packet.as_dict())),
                      'within_deadline':False, 'scope_violations':['interrupted_execution']}
        return {**common, 'schema_version':'sovite-repository-candidate-export/v1', 'kind':'repository-recovery-artifact', 'run_id':job.id,
                'outcome':outcome_for(job, packet.attempt_id), 'receipt_projection':projection,
                'receipt_projection_sha256':sha(_canonical_json(projection)), 'bundle_sha256':sha(bundle),
                'bundle_base64':base64.b64encode(bundle).decode()}


repository_runtime._builtin_driver = lambda driver, platform: ScriptedDriver(driver['profile'])
settings = Settings(**config['execution_settings'])
platform = Platform(settings)

if command == 'init':
    platform.db.migrate(); platform.initialize()
    print(platform.active()[1])
elif command == 'serve':
    import uvicorn
    from sovite.api import create_app
    app = create_app(settings, platform)
    assert app.state.repository_runtime.diagnostic == 'repository_runtime_composed', app.state.repository_runtime.diagnostic
    uvicorn.run(app, host='127.0.0.1', port=config['ports']['execution'], ssl_certfile=config['cert'], ssl_keyfile=config['key'],
                log_level='warning')
elif command == 'worker':
    runtime = repository_runtime.compose_repository_runtime(settings, platform)
    asyncio.run(Worker(platform, repository_run_executor=runtime.execution).run())
elif command == 'candidate':
    # Protected output-owner side: the bytes a reviewer releases, not a caller route.
    runtime = repository_runtime.compose_repository_runtime(settings, platform)
    run_id, attempt_id = sys.argv[3:]
    content = runtime.publication.exporter._prepare_for_owner_review(run_id, attempt_id, principal_id=config['caller'],
                                                                     workspace_id=config['packet_workspace'])
    print(json.dumps({'content':content, 'source_digest':'sha256:'+platform.get_job(run_id).artifact_sha256,
                      'generation':platform.active()[1]}))
elif command == 'record':
    from sqlalchemy import text
    job = platform.get_job(sys.argv[3])
    with platform.db.engine.connect() as connection:
        actions = [row[0] for row in connection.execute(text('SELECT action FROM execution.audit_events WHERE target = :id ORDER BY sequence'), {'id':job.id})]
    print(json.dumps({'status':job.status, 'error_code':job.error_code, 'attempts':job.attempts, 'updated_at':job.updated_at,
                      'artifact':job.artifact_sha256, 'run':job.resolved['repository_run'],
                      'audit_chain_valid':platform.db.verify_audit()['valid'],
                      'audit_actions':actions}, sort_keys=True, default=str))
