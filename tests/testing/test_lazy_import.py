"""`import bast.testing` costs nothing: no optional dependency is imported until a client is built."""

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_importing_bast_testing_imports_no_optional_dependency() -> None:
    code = (
        "import sys, bast.testing\n"
        "bad = [m for m in ('httpx', 'mcp', 'pytest', 'redis') if m in sys.modules]\n"
        "assert not bad, bad\n"
        "bast.testing.TestFile, bast.testing.upload_reference\n"
        "bad = [m for m in ('httpx', 'mcp', 'pytest', 'redis', 'python_multipart') if m in sys.modules]\n"
        "assert not bad, bad\n"
        "bast.testing.TestClient\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
