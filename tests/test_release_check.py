import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_tree_has_no_secrets_or_internal_names():
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "release_check.py")],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
