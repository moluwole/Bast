"""The quickstart copies the shop out of the checkout (`cp -r ../Bast/examples/shop ./shop`) and
serves it as `APP_MODULE=shop.app:app`: the copy must import nothing under `examples.`."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_the_copied_shop_builds_and_reads_its_schedule(tmp_path: Path) -> None:
    shutil.copytree(REPO / "examples" / "shop", tmp_path / "shop", ignore=shutil.ignore_patterns("__pycache__"))
    script = (
        "import json, sys\n"
        "import shop.app\n"
        "from bast.config import load_schedule\n"
        "entries = load_schedule('shop.config')\n"
        "print(json.dumps({'schedule': [e.name for e in entries], "
        "'examples': sorted(m for m in sys.modules if m == 'examples' or m.startswith('examples.'))}))\n"
    )
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(tmp_path),
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/shop.db",
        "APP_KEY": "quickstart-copy-test-key-at-least-32-bytes",
        "QUEUE_DRIVER": "memory",
        "REALTIME_BROKER": "memory",
        "APP_URL": "http://127.0.0.1:8000",
        "APP_ENV": "local",  # as `panther new` writes into the quickstart's .env
    }
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, cwd=tmp_path, env=environment, timeout=60
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout.strip().splitlines()[-1])
    assert seen == {"schedule": ["pending-orders"], "examples": []}
