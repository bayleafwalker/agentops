"""Rebuild the accepted delivery from its owners alone.

Runs as another principal with no access to the controller's state directory and
imports nothing from the consumer. It trusts only what the work owner, Workspace
and the canonical Git remote return now, and repeats the trusted check itself.
"""
import asyncio
import base64
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from vuoro_client import AsyncVuoroClient
from vuoro_client.profile import load_profile

profile, repo_id, item_id, remote, check = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4], sys.argv[5]


def expect(value, reason):
    if not value: raise SystemExit('reconstruction refused: ' + reason)


def git(repo, *args, ok=(0,)):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True)
    expect(result.returncode in ok, 'git ' + args[0] + ': ' + result.stderr.decode()[-300:])
    return result


async def main():
    async with AsyncVuoroClient(load_profile(profile), lambda ref: Path(ref[5:]).read_text().strip()) as client:
        item = (await client.invoke('work.read.item', {'item_id':item_id}, repo_id=repo_id))['item']
        decisions = await client.invoke('work.read.item-decisions', {'item_id':item_id}, repo_id=repo_id)
        lease = await client.invoke('work.lease.read-v1', {'item_id':item_id}, repo_id=repo_id)
        accepted = [d for d in decisions['decisions'] if d['id'] == decisions['terminal_decision_id'] and d['kind'] == 'accept']
        settled = [r for r in lease['outcome_reports'] if r['disposition'] == 'settled']
        expect(item['status'] == 'done' and len(accepted) == 1 and len(settled) == 1, 'not exactly one accepted outcome')
        report = settled[0]; evidence = report['payload']; retained = evidence['retained']
        expect(report['decision_id'] == accepted[0]['id'] and report['payload_digest'] in accepted[0]['evidence_digests'],
               'decision does not cover this evidence')
        expect(accepted[0]['release_digest'] == evidence['basis']['current_release_digest'], 'accepted on another basis')
        version = await client.invoke('knowledge.artifact.download-v1', {'workspace_id':retained['workspace_id'],
            'artifact_id':retained['artifact_id'], 'version':retained['version_id']})
    raw = base64.b64decode(version['content_base64'], validate=True)
    expect(hashlib.sha256(raw).hexdigest() == retained['sha256'], 'retained bytes changed')
    export = json.loads(raw); bundle = base64.b64decode(export['bundle_base64'], validate=True)
    expect(export['base_sha'] == evidence['base'] and export['tip_sha'] == evidence['candidate'], 'retained candidate differs')
    expect(hashlib.sha256(bundle).hexdigest() == export['bundle_sha256'], 'bundle changed')
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary); repo = root/'rebuilt'; repo.mkdir(); (root/'candidate.bundle').write_bytes(bundle)
        git(repo, 'init', '-q', '-b', 'main'); git(repo, 'remote', 'add', 'origin', remote)
        # Only the base first: the candidate has to come from the retained bundle.
        git(repo, 'fetch', '-q', 'origin', evidence['base'])
        expect(git(repo, 'cat-file', '-e', evidence['candidate'], ok=(0, 1, 128)).returncode, 'candidate already in the base')
        git(repo, 'fetch', '-q', str(root/'candidate.bundle'), 'refs/heads/candidate')
        expect(git(repo, 'rev-parse', 'FETCH_HEAD').stdout.decode().strip() == evidence['candidate'], 'rebuilt another commit')
        patch = git(repo, 'diff', '--binary', '--no-ext-diff', '--no-textconv', '--no-renames', evidence['base'], evidence['candidate'], '--').stdout
        expect(hashlib.sha256(patch).hexdigest() == export['patch_sha256'], 'rebuilt patch differs')
        git(repo, 'fetch', '-q', 'origin', 'refs/heads/main:refs/remotes/origin/main')
        git(repo, 'merge-base', '--is-ancestor', evidence['candidate'], 'origin/main')
        landed = git(repo, 'rev-parse', 'origin/main').stdout.decode().strip()
        git(repo, 'checkout', '-q', '--detach', evidence['candidate'])
        checked = subprocess.run([check, str(repo), evidence['base'], evidence['candidate']], capture_output=True, text=True)
        expect(checked.returncode == 0, 'trusted check failed: ' + checked.stdout[-500:] + checked.stderr[-500:])
    print(json.dumps({'item_status':item['status'], 'decision_id':accepted[0]['id'], 'work_run_id':report['run_id'],
        'principal_id':report['principal_id'], 'base':evidence['base'], 'candidate':evidence['candidate'], 'canonical_main':landed,
        'patch_sha256':export['patch_sha256'], 'retained_sha256':retained['sha256'],
        'tests':re.findall(r'Ran \d+ tests?', checked.stdout + checked.stderr),
        'predecessor_executions':evidence.get('predecessor_executions', [])}))

asyncio.run(main())
