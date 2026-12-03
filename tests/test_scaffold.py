"""`panther new` and `panther create:model|action|policy` (a generated project in a temporary directory)."""

import re
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

from bast.cli import main

runner = CliRunner()
ROOT = Path(__file__).resolve().parent.parent

SERVE = """
from starlette.testclient import TestClient

from app import app

with TestClient(app) as client:
    {checks}
"""


def _purge_project_modules() -> None:
    for name in [n for n in sys.modules if n.split(".")[0] in {"config", "app", "models", "actions", "policies"}]:
        del sys.modules[name]


@pytest.fixture(autouse=True)
def _isolated_modules() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    _purge_project_modules()
    yield
    _purge_project_modules()


@pytest.fixture
def new_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["new", "acme"])
    assert result.exit_code == 0, result.output
    monkeypatch.chdir(tmp_path / "acme")
    return tmp_path / "acme"


def _python(root: Path, code: str) -> subprocess.CompletedProcess[str]:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(root)}
    return subprocess.run(
        [sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True, timeout=120, check=False
    )


def test_new_project_starts_with_no_features_and_serves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["new", "acme"])
    assert result.exit_code == 0, result.output
    root = tmp_path / "acme"
    for name in (
        "app.py",
        "config/__init__.py",
        "config/app.py",
        "models/__init__.py",
        "actions/__init__.py",
        "policies/__init__.py",
        ".env.example",
        ".env",
        ".gitignore",
    ):
        assert (root / name).is_file(), name
    assert "features: list[str] = []" in (root / "config" / "app.py").read_text()
    env = (root / ".env").read_text()
    key = re.search(r"^APP_KEY=(\S{64})$", env, re.M)
    assert key is not None
    assert key.group(1) not in result.output  # the key is never printed
    assert re.search(r"^APP_KEY=$", (root / ".env.example").read_text(), re.M)
    assert stat.S_IMODE((root / ".env").stat().st_mode) == 0o600
    for setting in ("APP_NAME", "DATABASE_URL", "MAIL_FROM_ADDRESS", "GRAPHQL_IDE", "ORGANIZATION_HEADER"):
        assert setting in env
    ignored = (root / ".gitignore").read_text().split()
    assert {".env", ".venv/", "__pycache__/", "*.db"} <= set(ignored)

    served = _python(root, SERVE.format(checks='print(client.get("/health").status_code)'))
    assert served.returncode == 0, served.stderr
    assert served.stdout.strip() == "200"


def test_new_refuses_non_empty_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "acme").mkdir()
    (tmp_path / "acme" / "keep.txt").write_text("mine")
    result = runner.invoke(main, ["new", "acme"])
    assert result.exit_code != 0
    assert "not an empty directory" in result.output
    assert sorted(p.name for p in (tmp_path / "acme").iterdir()) == ["keep.txt"]
    (tmp_path / "empty").mkdir()
    assert runner.invoke(main, ["new", "empty"]).exit_code == 0


def test_create_action_is_picked_up_without_registration(new_project: Path) -> None:
    result = runner.invoke(main, ["create:action", "Ping"])
    assert result.exit_code == 0, result.output
    assert (new_project / "actions" / "ping.py").is_file()
    # The template's policy is a placeholder that nothing registers yet: the app still starts,
    # and the action is served once a policy by that name exists.
    assert 'policy = "pings.ping"' in (new_project / "actions" / "ping.py").read_text()
    policy = runner.invoke(main, ["create:policy", "Ping"])
    assert policy.exit_code == 0, policy.output
    path = new_project / "policies" / "ping.py"
    path.write_text(path.read_text().replace("actor.type != \"anonymous\"", "True"))  # allow the anonymous probe
    served = _python(new_project, SERVE.format(checks='r = client.post("/api/ping"); print(r.status_code, r.json())'))
    assert served.returncode == 0, served.stderr
    assert served.stdout.strip().startswith("200"), served.stdout


def test_create_model_warns_without_database(new_project: Path) -> None:
    result = runner.invoke(main, ["create:model", "OrderItem"])
    assert result.exit_code == 0
    assert "'database' feature is off" in result.output
    text = (new_project / "models" / "order_item.py").read_text()
    assert "class OrderItem(Model):" in text
    (new_project / "config" / "app.py").write_text('features: list[str] = ["database"]\n')
    _purge_project_modules()
    quiet = runner.invoke(main, ["create:model", "Customer"])
    assert quiet.exit_code == 0
    assert "WARNING" not in quiet.output
    assert (new_project / "models" / "customer.py").is_file()


def test_create_refuses_to_overwrite(new_project: Path) -> None:
    for kind, folder in (("model", "models"), ("action", "actions"), ("policy", "policies")):
        assert runner.invoke(main, [f"create:{kind}", "Thing"]).exit_code == 0
        file = new_project / folder / "thing.py"
        file.write_text("# edited")
        again = runner.invoke(main, [f"create:{kind}", "Thing"])
        assert again.exit_code != 0
        assert "already exists" in again.output
        assert file.read_text() == "# edited"


def test_create_rejects_unusable_names(new_project: Path) -> None:
    for bad in ("Action", "Model", "9lives", "a.b"):
        assert runner.invoke(main, ["create:action", bad]).exit_code != 0
    assert list((new_project / "actions").iterdir()) == [new_project / "actions" / "__init__.py"]


def test_generated_project_passes_pyright(new_project: Path) -> None:
    (new_project / "config" / "app.py").write_text('features: list[str] = ["database"]\n')
    for kind in ("model", "action", "policy"):
        assert runner.invoke(main, [f"create:{kind}", "ApproveOrder"]).exit_code == 0
    (new_project / "pyrightconfig.json").write_text('{"typeCheckingMode": "strict", "pythonVersion": "3.12"}')
    pyright = ROOT / ".venv" / "bin" / "pyright"
    result = subprocess.run(
        [str(pyright), "--pythonpath", sys.executable, str(new_project)],
        cwd=new_project,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 errors" in result.stdout
