"""Bounded workbench presence projection over explicitly selected SSH hosts."""
from __future__ import annotations

import argparse
import concurrent.futures
import glob
import json
import math
import os
import re
import selectors
import shlex
import subprocess
import time
from pathlib import Path
from typing import Callable


SCHEMA = 'agentops-workbench-presence/v1'
FLEET_SCHEMA = 'agentops-workbench-fleet/v1'
HOST = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
KEY = re.compile(r'(codex|claude|opencode):[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
STATES = {'idle', 'working', 'stalled', 'interrupted', 'failed', 'unknown',
          'needs-attention', 'done', 'parked'}
COVERAGE = {'observed', 'not-found', 'partial', 'unavailable'}
TOOLS = {'codex', 'claude', 'opencode'}
SOURCES = TOOLS | {'ci-wake'}
MAX_ROWS = 1000
MAX_RESPONSE_BYTES = 512 * 1024
FRESH_SECONDS = 120
FUTURE_SECONDS = 30


def options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--days', type=int, default=7, help='activity days, 0 for all')
    parser.add_argument('--limit', type=int, default=200, help='maximum sessions per host (1–1000)')
    parser.add_argument('--hidden', action='store_true', help='include subagent and non-interactive threads')
    parser.add_argument('--archived', action='store_true', help='include archived threads')


def check_query(request: dict) -> None:
    if (not isinstance(request, dict) or set(request) != {'days', 'limit', 'hidden', 'archived'}
            or type(request['days']) is not int or not 0 <= request['days'] <= 3650
            or type(request['limit']) is not int or not 1 <= request['limit'] <= MAX_ROWS
            or type(request['hidden']) is not bool or type(request['archived']) is not bool):
        raise ValueError('days must be 0–3650 and limit 1–1000')


def query(args) -> dict:
    request = {'days': args.days, 'limit': args.limit, 'hidden': args.hidden, 'archived': args.archived}
    check_query(request)
    return request


def snapshot(threads, coverage: dict, request: dict, now: float, *, windows_observed: bool) -> dict:
    """Only session locators and coarse observations cross the host boundary."""
    check_query(request)
    coverage = dict(coverage)
    rows = []
    seen = set()
    for thread in threads:
        key = thread.key
        if not KEY.fullmatch(key) or not valid_time(thread.updated) or thread.updated > now + FUTURE_SECONDS or key in seen:
            coverage[thread.tool] = 'partial'
            continue
        seen.add(key)
        state = {'need': 'needs-attention'}.get(thread.says, thread.says) or thread.state
        rows.append({'key': key, 'updated_at': thread.updated,
                     'state': state if state in STATES else 'unknown',
                     'window_open': bool(thread.window) if windows_observed and not thread.maybe else None,
                     'waiting_for_ci': True if thread.ci else False if coverage['ci-wake'] == 'observed' else None})
    rows.sort(key=lambda row: (-row['updated_at'], row['key']))
    return {'schema': SCHEMA, 'observed_at': now, 'query': dict(request),
            'coverage': coverage, 'truncated': len(rows) > request['limit'],
            'sessions': rows[:request['limit']]}


def valid_time(value) -> bool:
    return type(value) in (float, int) and 0 <= value <= 253402300799 and math.isfinite(value)


def valid_snapshot(data, request: dict) -> bool:
    if not isinstance(data, dict) or set(data) != {'schema', 'observed_at', 'query', 'coverage', 'truncated', 'sessions'}:
        return False
    try:
        check_query(data['query'])
    except ValueError:
        return False
    if data['schema'] != SCHEMA or data['query'] != request or not valid_time(data['observed_at']):
        return False
    coverage, sessions = data['coverage'], data['sessions']
    if (type(data['truncated']) is not bool or not isinstance(coverage, dict) or set(coverage) != SOURCES
            or any(not isinstance(value, str) or value not in COVERAGE for value in coverage.values())
            or not isinstance(sessions, list) or len(sessions) > request['limit']
            or (data['truncated'] and len(sessions) != request['limit'])):
        return False
    keys = set()
    for row in sessions:
        if not isinstance(row, dict) or set(row) != {'key', 'updated_at', 'state', 'window_open', 'waiting_for_ci'}:
            return False
        key = row['key']
        if (not isinstance(key, str) or not KEY.fullmatch(key) or key in keys
                or not valid_time(row['updated_at']) or row['updated_at'] > data['observed_at'] + FUTURE_SECONDS
                or not isinstance(row['state'], str) or row['state'] not in STATES
                or (row['window_open'] is not None and type(row['window_open']) is not bool)
                or (row['waiting_for_ci'] is not None and type(row['waiting_for_ci']) is not bool)
                or (row['waiting_for_ci'] is False and coverage['ci-wake'] != 'observed')
                or coverage[key.split(':', 1)[0]] in {'not-found', 'unavailable'}):
            return False
        keys.add(key)
    return True


def observe(host: str, data: dict, request: dict, now: float) -> dict:
    if not valid_snapshot(data, request):
        return unavailable(host, now, 'invalid-response')
    age = now - data['observed_at']
    status = 'observed'
    if age < -FUTURE_SECONDS or age > FRESH_SECONDS:
        status = 'stale'
    elif data['truncated'] or any(value in {'partial', 'unavailable'} for value in data['coverage'].values()):
        status = 'partial'
    return {'host': host, 'status': status, 'received_at': now, 'snapshot': data}


def unavailable(host: str, now: float, reason: str) -> dict:
    return {'host': host, 'status': 'unavailable', 'received_at': now, 'reason': reason, 'snapshot': None}


def bounded_ssh(command: list[str], *, timeout: float) -> subprocess.CompletedProcess:
    deadline = time.monotonic() + timeout
    captured = bytearray()
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = max(0, deadline - time.monotonic())
                    if not selector.select(remaining):
                        raise subprocess.TimeoutExpired(command, timeout)
                    chunk = os.read(proc.stdout.fileno(), min(65536, MAX_RESPONSE_BYTES + 1 - len(captured)))
                    if not chunk:
                        break
                    captured.extend(chunk)
                    if len(captured) > MAX_RESPONSE_BYTES:
                        return subprocess.CompletedProcess(command, 1, bytes(captured))
            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
            return subprocess.CompletedProcess(command, code, bytes(captured))
        finally:
            if proc.poll() is None:
                proc.kill()


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def configured_aliases(home: Path) -> set[str]:
    """Literal user-enrolled Host aliases, including user-config Includes.

    This is only an allowlist; OpenSSH still applies the actual configuration
    and authenticates the endpoint. Wildcards and negations enroll no alias.
    """
    base = home / '.ssh'
    pending = [base / 'config']
    visited = set()
    aliases = set()
    while pending:
        path = pending.pop()
        resolved = path.resolve()
        if resolved in visited:
            continue
        if len(visited) >= 64:
            raise ValueError('SSH alias configuration includes too many files')
        visited.add(resolved)
        try:
            with path.open(encoding='utf-8') as stream:
                contents = stream.read(1024 * 1024 + 1)
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError) as exc:
            raise ValueError('SSH alias configuration is unavailable') from exc
        if len(contents) > 1024 * 1024:
            raise ValueError('SSH alias configuration is too large')
        for line in contents.splitlines():
            tokens = shlex.split(line, comments=True)
            if not tokens:
                continue
            directive, sep, first = tokens[0].partition('=')
            values = ([first] if sep and first else []) + tokens[1:]
            if directive.lower() == 'host':
                aliases.update(value.lower() for value in values if HOST.fullmatch(value))
            if directive.lower() == 'include':
                for value in values:
                    pattern = Path(value.replace('~/', str(home) + '/', 1) if value.startswith('~/') else value)
                    if not pattern.is_absolute():
                        pattern = base / pattern
                    pending.extend(Path(match) for match in glob.glob(str(pattern)))
    return aliases


def require_alias(host: str, allowed_hosts: set[str]) -> None:
    if not HOST.fullmatch(host) or host.lower() == 'local' or host.lower() not in allowed_hosts:
        raise ValueError('host must be a literal alias in the user SSH configuration')


def remote(host: str, request: dict, *, allowed_hosts: set[str], run: Callable = bounded_ssh,
           clock: Callable = time.time) -> dict:
    check_query(request)
    require_alias(host, allowed_hosts)
    # SSH's remote command contains only fixed words, validated integers and fixed flags.
    command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'StrictHostKeyChecking=yes',
               '--', host, 'agentops', 'workbench', 'presence', '--days', str(request['days']),
               '--limit', str(request['limit'])]
    for key in ('hidden', 'archived'):
        if request[key]:
            command.append('--' + key)
    try:
        proc = run(command, timeout=15)
    except subprocess.TimeoutExpired:
        return unavailable(host, clock(), 'timeout')
    except OSError:
        return unavailable(host, clock(), 'ssh-unavailable')
    now = clock()
    if len(proc.stdout) > MAX_RESPONSE_BYTES:
        return unavailable(host, now, 'response-too-large')
    if proc.returncode != 0:
        return unavailable(host, now, 'remote-command-failed')
    try:
        data = json.loads(proc.stdout, object_pairs_hook=unique_pairs)
    except (ValueError, UnicodeError, RecursionError):
        return unavailable(host, now, 'invalid-response')
    return observe(host, data, request, now)


def fleet(local: dict, hosts: list[str], request: dict, now: float, *, allowed_hosts: set[str],
          fetch: Callable = remote) -> dict:
    check_query(request)
    if len(hosts) > 16 or len({host.lower() for host in hosts}) != len(hosts):
        raise ValueError('select up to 16 distinct SSH aliases')
    for host in hosts:
        require_alias(host, allowed_hosts)
    records = [observe('local', local, request, now)]
    if hosts:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(hosts))) as pool:
            records.extend(pool.map(lambda host: fetch(host, request, allowed_hosts=allowed_hosts), hosts))
    return {'schema': FLEET_SCHEMA, 'query': dict(request), 'hosts': records}


def table(result: dict, now: float, age: Callable) -> str:
    lines = ['HOST  OBSERVATION  SESSIONS  COVERAGE']
    sessions = []
    for record in result['hosts']:
        host, data = record['host'], record['snapshot']
        if not data:
            lines.append(f"{host}  {record['status']}  ?  {record['reason']}")
            continue
        coverage = ', '.join(f'{tool}={state}' for tool, state in sorted(data['coverage'].items()))
        count = str(len(data['sessions'])) + ('+' if data['truncated'] else '')
        lines.append(f"{host}  {record['status']}  {count}  {coverage}")
        sessions.extend((host, record['status'], row) for row in data['sessions'])
    if sessions:
        lines.extend(('', 'HOST  OBSERVATION  AGE  STATE  THREAD'))
    for host, status, row in sorted(sessions, key=lambda item: (-item[2]['updated_at'], item[0], item[2]['key'])):
        state = row['state'] + ('+ci' if row['waiting_for_ci'] else '')
        lines.append(f"{host}  {status}  {age(now - row['updated_at'])}  {state}  {row['key']}")
    return '\n'.join(lines)
