"""Presence emits bounded metadata and checks the remote observation envelope."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workbench as wb
import workbench_presence as presence

NOW = 1_800_000_000.0
QUERY = {'days': 7, 'limit': 2, 'hidden': False, 'archived': False}
COVERAGE = {'codex': 'observed', 'claude': 'not-found', 'opencode': 'partial', 'ci-wake': 'observed'}


def observed(query=QUERY, now=NOW):
    row = wb.Thread('codex', 'native-id', '/private/directory', 'private title', now - 60,
                    state='working', branch='private branch', reason='private reason', ci='private CI')
    return presence.snapshot([row], COVERAGE, query, now, windows_observed=False)


def test_presence_projection_with_unknown_window_and_partial_coverage():
    data = observed()
    assert data['schema'] == presence.SCHEMA
    assert data['coverage'] == COVERAGE
    assert data['sessions'] == [{'key': 'codex:native-id', 'updated_at': NOW - 60, 'state': 'working',
                                 'window_open': None, 'waiting_for_ci': True}]
    assert 'private' not in json.dumps(data)
    assert presence.valid_snapshot(data, QUERY)
    assert presence.observe('peer', data, QUERY, NOW)['status'] == 'partial'


def test_projection_rejects_bad_native_ids_and_deduplicates_before_bound():
    rows = [wb.Thread('codex', ident, None, '', NOW - i) for i, ident in
            enumerate(['fresh', 'bad\nvalue', 'old', 'old', 'extra'])]
    data = presence.snapshot(rows, COVERAGE, QUERY, NOW, windows_observed=True)
    assert [r['key'] for r in data['sessions']] == ['codex:fresh', 'codex:old']
    assert data['truncated'] and data['coverage']['codex'] == 'partial'
    assert all(r['window_open'] is False for r in data['sessions'])
    assert COVERAGE['codex'] == 'observed'


def test_store_coverage_distinguishes_missing_unreadable_and_partial(monkeypatch, tmp_path):
    def missing(*_):
        raise wb.StoreMissing

    def corrupt(*_):
        raise OSError('private error')

    def partial(stores, since, wanted, now, warn):
        warn('partial WAL read')
        return []

    monkeypatch.setattr(wb, 'ADAPTERS', {'codex': missing, 'claude': corrupt, 'opencode': partial})
    coverage, warnings = {}, []
    stores = wb.Stores(*(tmp_path for _ in range(4)))
    assert wb.collect(stores, now=NOW, coverage=coverage, warn=warnings.append) == []
    assert coverage == {'codex': 'not-found', 'claude': 'unavailable', 'opencode': 'partial', 'ci-wake': 'observed'}
    assert len(warnings) == 2


def test_remote_scope_is_fixed_and_failure_has_no_raw_output():
    commands = []

    def run(command, *, timeout):
        commands.append(command)
        assert timeout == 15
        return subprocess.CompletedProcess(command, 0, json.dumps(observed()).encode())

    out = presence.remote('worker-a', QUERY, allowed_hosts={'worker-a'}, run=run, clock=lambda: NOW)
    assert out['status'] == 'partial' and commands[0][-9:] == [
        '--', 'worker-a', 'agentops', 'workbench', 'presence', '--days', '7', '--limit', '2']
    assert 'StrictHostKeyChecking=yes' in commands[0]
    with pytest.raises(ValueError):
        presence.remote('-oProxyCommand=bad', QUERY, allowed_hosts={'worker-a'}, run=run)
    with pytest.raises(ValueError):
        presence.remote('worker-a', {**QUERY, 'days': '1; bad'}, allowed_hosts={'worker-a'}, run=run)
    with pytest.raises(ValueError):
        presence.remote('not-configured.example', QUERY, allowed_hosts={'worker-a'}, run=run)
    failed = presence.remote('worker-a', QUERY, allowed_hosts={'worker-a'}, run=lambda *a, **k: subprocess.CompletedProcess([], 1, b'private'), clock=lambda: NOW)
    assert failed['status'] == 'unavailable' and 'private' not in json.dumps(failed)


def test_remote_snapshot_has_explicit_stale_and_invalid_outcomes():
    data = observed()
    assert presence.observe('worker', data, QUERY, NOW + 1000)['status'] == 'stale'
    assert presence.observe('worker', data, QUERY, NOW - 1000)['status'] == 'stale'
    data['sessions'][0]['title'] = 'unrequested field'
    assert presence.observe('worker', data, QUERY, NOW)['status'] == 'unavailable'
    data = observed()
    data['sessions'].append(data['sessions'][0])
    assert not presence.valid_snapshot(data, QUERY)
    data = observed()
    data['observed_at'] = 10 ** 400
    assert not presence.valid_snapshot(data, QUERY)
    data = observed()
    data['query']['days'] = True
    assert not presence.valid_snapshot(data, QUERY)


def test_fleet_keeps_host_identity_and_missing_peers():
    local = observed()
    any_missing = presence.unavailable('b', NOW, 'timeout')
    result = presence.fleet(local, ['a', 'b'], QUERY, NOW, allowed_hosts={'a', 'b'},
                            fetch=lambda host, request, **kw: presence.observe(host, observed(), request, NOW) if host == 'a' else any_missing)
    assert result['schema'] == presence.FLEET_SCHEMA
    assert [(r['host'], r['status']) for r in result['hosts']] == [('local', 'partial'), ('a', 'partial'), ('b', 'unavailable')]
    table = presence.table(result, NOW, wb.age)
    assert table.count('codex:native-id') == 2 and 'b  unavailable  ?  timeout' in table
    with pytest.raises(ValueError):
        presence.fleet(local, ['a', 'A'], QUERY, NOW, allowed_hosts={'a'})


def test_bounded_ssh_limits_output_and_time(monkeypatch):
    monkeypatch.setattr(presence, 'MAX_RESPONSE_BYTES', 32)
    result = presence.bounded_ssh([sys.executable, '-c', 'print("a" * 5000)'], timeout=2)
    assert len(result.stdout) == 33
    result = presence.bounded_ssh([sys.executable, '-c', 'print("ok")'], timeout=2)
    assert result.stdout == b'ok\n' and result.returncode == 0
    with pytest.raises(subprocess.TimeoutExpired):
        presence.bounded_ssh([sys.executable, '-c', 'import time; time.sleep(10)'], timeout=0.1)


def test_presence_cli_uses_metadata_only(monkeypatch, capsys, tmp_path):
    def collect(stores, *, coverage, **kw):
        coverage.update(COVERAGE)
        return [wb.Thread('codex', 'thread', '/private', 'private title', NOW - 10)]

    monkeypatch.setattr(wb, 'collect', collect)
    monkeypatch.setattr(wb.time, 'time', lambda: NOW)
    monkeypatch.setattr(wb.Desk, 'from_env', lambda env: None)
    assert wb.main(['presence', '--limit', '1'], env={'HOME': str(tmp_path)}) == 0
    output = capsys.readouterr().out
    assert 'private' not in output
    assert json.loads(output)['sessions'][0]['key'] == 'codex:thread'
    assert wb.main(['presence', '--limit', '0'], env={'HOME': str(tmp_path)}) == 2


def test_literal_ssh_aliases_read_included_config_only(tmp_path):
    ssh = tmp_path / '.ssh'
    (ssh / 'conf.d').mkdir(parents=True)
    (ssh / 'config').write_text('Host worker-a worker-b *.example !bad\nInclude conf.d/*.conf\n')
    (ssh / 'conf.d' / 'lab.conf').write_text('Host=worker-c\n    HostName example.test\n')
    assert presence.configured_aliases(tmp_path) == {'worker-a', 'worker-b', 'worker-c'}


def test_malformed_ci_wait_makes_negative_wait_status_unknown(tmp_path):
    stores = wb.Stores(*(tmp_path for _ in range(4)))
    (tmp_path / 'wait.json').write_text('{malformed')
    coverage = dict(COVERAGE)
    assert wb.pending_ci(stores, NOW, coverage) == {}
    assert coverage['ci-wake'] == 'partial'
    row = wb.Thread('codex', 'session', None, '', NOW)
    data = presence.snapshot([row], coverage, QUERY, NOW, windows_observed=False)
    assert data['sessions'][0]['waiting_for_ci'] is None
    assert presence.observe('peer', data, QUERY, NOW)['status'] == 'partial'
    data["sessions"][0]["waiting_for_ci"] = False
    assert not presence.valid_snapshot(data, QUERY)
