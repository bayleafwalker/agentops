#!@PYTHON@
"""Deterministic stand-in for independent review: scope, size and authorship of the exact candidate."""
import subprocess
import sys

checkout, base, candidate = sys.argv[1:]
git = lambda *args: subprocess.run(['git', '-C', checkout, *args], check=True, capture_output=True, text=True).stdout
paths = git('diff', '--name-only', base, candidate).split()
added, removed, _ = git('diff', '--numstat', base, candidate).split(maxsplit=2)
print('reviewed', paths, added, removed)
ok = (paths == ['scripts/repository_delivery.py'] and int(added) + int(removed) <= 60
      and git('rev-list', '--count', base + '..' + candidate).strip() == '1' and not git('diff', '--check', base, candidate))
compile(git('show', candidate + ':' + paths[0]), paths[0], 'exec')
sys.exit(0 if ok else 1)
