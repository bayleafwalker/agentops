#!@PYTHON@
"""Trusted check: the recorded regression fails on the base and the suite passes on the candidate."""
import io
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

SUITE, REGRESSION = Path('@SUITE@'), 'test_canonical_integration_cannot_inherit_a_foreign_git_directory'
checkout, base, candidate = sys.argv[1:]


def run(commit, *select):
    with tempfile.TemporaryDirectory() as temporary:
        archive = subprocess.run(['git', '-C', checkout, 'archive', commit, 'scripts'], check=True, capture_output=True).stdout
        tarfile.open(fileobj=io.BytesIO(archive)).extractall(temporary, filter='data')
        # The suite comes from the trusted host, never from the candidate.
        target = Path(temporary)/'scripts/tests/test_repository_delivery.py'; target.write_bytes(SUITE.read_bytes())
        result = subprocess.run([sys.executable, '-B', str(target), *select], cwd=temporary, capture_output=True, text=True)
        print(commit, select, result.returncode, result.stderr[-1500:])
        return result


before = run(base, 'DeliveryArtifactTests.' + REGRESSION)
if before.returncode == 0 or REGRESSION not in before.stderr or 'FAILED' not in before.stderr:
    sys.exit(2)  # the defect is not present on the base: nothing would be proven
sys.exit(0 if run(candidate).returncode == 0 else 1)
