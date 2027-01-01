"""Smoke-test an installed Bast distribution, as a user would meet it.

The release workflow (.github/workflows/release.yml) installs the built wheel, with the `sqlite` and
`testing` extras, into a clean virtual environment outside the checkout and runs this file with that
environment's Python:

    python scripts/smoke_wheel.py 2.0.0a1

It checks that:

1. `import bast` loads the installed package (not a checkout) at the expected version, and `bast.search` and
   `bast.ai`, the newest feature packages, import from it with only those extras installed;
2. `bast --help` and `panther --help` run;
3. `panther new` writes a project (the templates are package data), and that project's own test passes;
4. `panther run` serves that project, and `GET /health` answers 200.

It uses only the standard library and the installed Bast. Exit status 0 means every check passed.
"""

import importlib
import importlib.metadata
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[1]
FEATURE_PACKAGES = ("bast.search", "bast.ai")
"""Feature packages imported after `bast`: each must load from the wheel with only the `sqlite` and `testing` extras."""
SERVE_TIMEOUT = 60.0


def _step(message: str) -> None:
    print(f"smoke: {message}", flush=True)


def _bin(name: str) -> str:
    """The console script `name` next to this Python, so the checks use this environment's entry points."""
    folder = Path(sys.executable).parent
    for candidate in (folder / name, folder / f"{name}.exe"):
        if candidate.exists():
            return str(candidate)
    raise SystemExit(f"smoke: no {name!r} script next to {sys.executable}")


def _run(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=300, check=False)
    if result.returncode != 0:
        raise SystemExit(f"smoke: {' '.join(args)} exited {result.returncode}\n{result.stdout}\n{result.stderr}")
    return result.stdout


def _check_import(expected: str) -> None:
    import bast

    location = Path(bast.__file__).resolve()
    if location.is_relative_to(CHECKOUT / "src"):
        raise SystemExit(f"smoke: imported the checkout ({location}), not the installed wheel")
    if bast.__version__ != expected:
        raise SystemExit(f"smoke: bast.__version__ is {bast.__version__}, expected {expected}")
    if importlib.metadata.version("Bast") != expected:
        raise SystemExit(f"smoke: installed metadata says {importlib.metadata.version('Bast')}, expected {expected}")
    _step(f"import bast {bast.__version__} from {location.parent}")
    for name in FEATURE_PACKAGES:
        module = importlib.import_module(name)
        if not Path(module.__file__ or "").resolve().is_relative_to(location.parent):
            raise SystemExit(f"smoke: {name} imported from {module.__file__}, not the installed wheel")
        _step(f"import {name}")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _serve(project: Path) -> None:
    port = _free_port()
    url = f"http://127.0.0.1:{port}/health"
    server = subprocess.Popen([_bin("panther"), "run", "--port", str(port)], cwd=project, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + SERVE_TIMEOUT
        while True:
            if server.poll() is not None:
                output = server.stdout.read() if server.stdout else ""
                raise SystemExit(f"smoke: panther run exited {server.returncode}\n{output}")
            try:
                with urllib.request.urlopen(url, timeout=2) as response:
                    status = int(response.status)
                break
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                if time.monotonic() > deadline:
                    raise SystemExit(f"smoke: {url} did not answer within {SERVE_TIMEOUT:.0f} s") from None
                time.sleep(0.5)
        if status != 200:
            raise SystemExit(f"smoke: GET {url} answered {status}")
        _step(f"panther run served GET /health: {status}")
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        raise SystemExit("usage: python scripts/smoke_wheel.py EXPECTED_VERSION")
    expected = argv[0]
    _check_import(expected)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for command in ("bast", "panther"):
            if "Usage:" not in _run([_bin(command), "--help"], cwd=work):
                raise SystemExit(f"smoke: {command} --help printed no usage")
            _step(f"{command} --help")
        _run([_bin("panther"), "new", "smoke_app"], cwd=work)
        project = work / "smoke_app"
        _step("panther new smoke_app")
        # The project's tests import its app.py; run them as the project's README says, with this Python.
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        _run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=project, env=env)
        _step("the new project's own test passed")
        _serve(project)
    _step("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
