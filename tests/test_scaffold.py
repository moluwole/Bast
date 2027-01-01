"""`panther new` and `panther create:model|action|policy` (a generated project in a temporary directory)."""

import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

from bast.cli import main
from bast.modules import FEATURES

runner = CliRunner()

SETTINGS = (
    "APP_NAME APP_KEY DEBUG DATABASE_URL MAIL_MAILER MAIL_HOST MAIL_PORT MAIL_USERNAME MAIL_PASSWORD "
    "MAIL_FROM_ADDRESS ACCESS_TOKEN_TTL REFRESH_TOKEN_TTL ORGANIZATION_HEADER MAX_PAGE_SIZE DEFAULT_PAGE_SIZE "
    "GRAPHQL_MAX_DEPTH GRAPHQL_MAX_ROOT_FIELDS GRAPHQL_MAX_RELATION_LOADS GRAPHQL_MAX_CONNECTIONS GRAPHQL_MAX_SUBSCRIPTIONS GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES GRAPHQL_IDE "
    "CORS_ALLOWED_ORIGINS CORS_ALLOWED_METHODS CORS_ALLOWED_HEADERS CORS_EXPOSED_HEADERS CORS_MAX_AGE"
).split()

SERVE = """
from starlette.testclient import TestClient

from app import app

with TestClient(app) as client:
    {checks}
"""


def _purge_project_modules() -> None:
    for name in [n for n in sys.modules if n.split(".")[0] in {"config", "app", "models", "actions", "policies", "views", "notifications"}]:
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
        "notifications/__init__.py",
        ".env.example",
        ".env",
        ".gitignore",
    ):
        assert (root / name).is_file(), name
    assert "features: list[str] = []" in (root / "config" / "app.py").read_text()
    catalogue = (root / "config" / "app.py").read_text()
    for feature in FEATURES:
        assert f'"{feature}"' in catalogue, f"the config/app.py catalogue does not list {feature!r}"
    env = (root / ".env").read_text()
    key = re.search(r"^APP_KEY=(\S{64})$", env, re.M)
    assert key is not None
    assert key.group(1) not in result.output  # the key is never printed
    assert re.search(r"^APP_KEY=$", (root / ".env.example").read_text(), re.M)
    assert stat.S_IMODE((root / ".env").stat().st_mode) == 0o600
    for setting in SETTINGS:
        assert re.search(rf"^(# )?{setting}=", env, re.M), setting
    for line in (
        "# CORS_ALLOWED_ORIGINS=",
        "# CORS_ALLOWED_METHODS=GET,POST,PUT,PATCH,DELETE",
        "# CORS_ALLOWED_HEADERS=Authorization,Content-Type",
        "# CORS_EXPOSED_HEADERS=Retry-After",
        "# CORS_MAX_AGE=600",
    ):
        assert re.search(rf"^{re.escape(line)}$", env, re.M), line  # CORS stays off, defaults shown
    ignored = (root / ".gitignore").read_text().split()
    assert {".env", ".venv/", "__pycache__/", "*.db"} <= set(ignored)

    served = _python(root, SERVE.format(checks='print(client.get("/health").status_code)'))
    assert served.returncode == 0, served.stderr
    assert served.stdout.strip() == "200"


def test_new_writes_test_setup(new_project: Path) -> None:
    for name in ("pytest.ini", "tests/__init__.py", "tests/conftest.py", "tests/test_health.py"):
        assert (new_project / name).is_file(), name
    conftest = (new_project / "tests" / "conftest.py").read_text()
    assert 'pip install "bast[sqlite,testing]"' in conftest
    for name in ("DATABASE_URL", "APP_URL", "APP_KEY", "QUEUE_DRIVER", "MAIL_MAILER", "APP_ENV"):
        assert name in conftest
    assert 'pytest_plugins = ["bast.testing.pytest"]' in conftest
    ini = (new_project / "pytest.ini").read_text()
    for line in ("asyncio_mode = auto", "asyncio_default_fixture_loop_scope = function", "pythonpath = .", "testpaths = tests"):
        assert line in ini


def test_new_project_app_has_factory(new_project: Path) -> None:
    text = (new_project / "app.py").read_text()
    assert "def create_app(settings: Settings | None = None) -> Bast:" in text
    assert "app = create_app()" in text
    served = _python(new_project, "import app; print(callable(app.create_app), app.app is not None)")
    assert served.returncode == 0, served.stderr
    assert served.stdout.strip() == "True True"


def test_new_project_tests_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(main, ["new", "demo"]).exit_code == 0
    demo = tmp_path / "demo"
    src = str(Path(__file__).resolve().parent.parent / "src")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=demo,
        env={"PATH": "/usr/bin:/bin", "HOME": str(demo), "PYTHONPATH": src},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "1 passed" in done.stdout


def test_new_sign_in_project_tests_pass_without_its_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh clone (or CI) has no `.env`, so no `APP_ENV=local`: the project's own test setup says it is a test,
    or the `auth` app it imports at start-up is refused by the sign-in protections check (17tnw2bv6un)."""
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(main, ["new", "demo", "--sign-in"]).exit_code == 0
    demo = tmp_path / "demo"
    (demo / ".env").unlink()
    src = str(Path(__file__).resolve().parent.parent / "src")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=demo,
        env={"PATH": "/usr/bin:/bin", "HOME": str(demo), "PYTHONPATH": src},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert " passed" in done.stdout


def test_new_project_env_turns_debug_on_and_example_keeps_it_off(new_project: Path) -> None:
    """The local .env is for development (DEBUG=true, so the GraphiQL playground is on, and APP_ENV=local, so the
    sign-in protections check is skipped); .env.example is the template for every other environment and keeps DEBUG
    off and APP_ENV at production. Otherwise .env is .env.example with a key."""
    env = (new_project / ".env").read_text()
    example = (new_project / ".env.example").read_text()
    assert re.search(r"^DEBUG=true$", env, re.M)
    assert not re.search(r"^#? ?DEBUG=false$", env, re.M)
    assert re.search(r"^# DEBUG=false$", example, re.M)
    assert not re.search(r"^DEBUG=", example, re.M)
    assert re.search(r"^APP_ENV=local$", env, re.M)
    assert not re.search(r"^#? ?APP_ENV=production$", env, re.M)
    assert re.search(r"^# APP_ENV=production$", example, re.M)
    assert not re.search(r"^APP_ENV=", example, re.M)
    assert re.search(r"^# GRAPHQL_IDE=", env, re.M)  # unset: follows DEBUG
    normalized = re.sub(r"^APP_KEY=\S+$", "APP_KEY=", env, flags=re.M)
    normalized = re.sub(r"^DEBUG=true$", "# DEBUG=false", normalized, flags=re.M)
    normalized = re.sub(r"^APP_ENV=local$", "# APP_ENV=production", normalized, flags=re.M)
    assert normalized == example


def test_new_project_serves_the_graphql_playground(new_project: Path) -> None:
    """Out of the box (DEBUG=true in .env, GRAPHQL_IDE unset) GET /graphql is the GraphiQL page."""
    check = (
        'page = client.get("/graphql", headers={"Accept": "text/html"}); '
        'print(page.status_code, "graphiql" in page.text.lower())'
    )
    served = _python(new_project, SERVE.format(checks=check))
    assert served.returncode == 0, served.stderr
    assert served.stdout.strip() == "200 True"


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


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        ("", "project name is required"),
        ("a/b", "is a path"),
        ("a\\b", "is a path"),
        (".", "letters, digits"),
        ("..", "letters, digits"),
        (".hidden", "letters, digits"),
        ("_private", "letters, digits"),
        ("acme.", "not ending with '.'"),
        ("my app", "letters, digits"),
        ("a:b", "letters, digits"),
        ("acme\n", "letters, digits"),
        ("café", "letters, digits"),
        ("a" * 256, "at most 255 characters"),
        ("con", "Windows reserves it"),
        ("NUL.txt", "Windows reserves it"),
        ("Com1", "Windows reserves it"),
    ],
)
def test_new_refuses_a_name_that_is_not_one_directory_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, problem: str
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    result = runner.invoke(main, ["new", name])
    assert result.exit_code != 0
    assert problem in result.output
    assert list(work.iterdir()) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["work"]  # nothing written outside it either


def test_new_refuses_an_absolute_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    result = runner.invoke(main, ["new", str(tmp_path / "elsewhere" / "acme")])
    assert result.exit_code != 0
    assert "is a path" in result.output
    assert sorted(p.name for p in tmp_path.iterdir()) == ["work"]
    assert list(work.iterdir()) == []


def test_new_refuses_a_symbolic_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "linked").symlink_to(outside, target_is_directory=True)
    monkeypatch.chdir(work)
    result = runner.invoke(main, ["new", "linked"])
    assert result.exit_code != 0
    assert "symbolic link" in result.output
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("name", ["acme", "my-app", "my_app2", "app.v2", "2fa", "console", "a" * 255])
def test_new_accepts_a_plain_directory_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["new", name])
    assert result.exit_code == 0, result.output
    assert (tmp_path / name / "app.py").is_file()


def test_create_action_is_picked_up_without_registration(new_project: Path) -> None:
    result = runner.invoke(main, ["create:action", "Ping"])
    assert result.exit_code == 0, result.output
    assert (new_project / "actions" / "ping.py").is_file()
    assert (new_project / "policies" / "ping.py").is_file()  # the paired policy stub
    assert "policies/ping.py" in result.output
    assert 'policy = "ping"' in (new_project / "actions" / "ping.py").read_text()  # one word: no noun
    # The project starts with no other edit, and the stub (signed-in callers only) guards the action.
    served = _python(
        new_project,
        SERVE.format(checks='r = client.post("/api/ping"); print(r.status_code, r.json()["error"]["code"] if r.status_code >= 400 else "")'),
    )
    assert served.returncode == 0, served.stderr
    assert served.stdout.split()[0] in {"401", "403"}, served.stdout
    path = new_project / "policies" / "ping.py"
    path.write_text(path.read_text().replace('actor.type != "anonymous"', "True"))  # allow the anonymous probe
    served = _python(new_project, SERVE.format(checks='r = client.post("/api/ping"); print(r.status_code, r.json())'))
    assert served.returncode == 0, served.stderr
    assert served.stdout.strip().startswith("200"), served.stdout


def test_create_action_keeps_an_existing_policy(new_project: Path) -> None:
    assert runner.invoke(main, ["create:policy", "Ping"]).exit_code == 0
    path = new_project / "policies" / "ping.py"
    path.write_text(path.read_text() + "# mine\n")
    result = runner.invoke(main, ["create:action", "Ping"])
    assert result.exit_code == 0, result.output
    assert "# mine" in path.read_text()
    assert "Kept existing" in result.output


def test_unregistered_policy_message_says_how_to_fix_it(new_project: Path) -> None:
    (new_project / "actions" / "hand.py").write_text(
        "from bast import Action, Context\n\n\nclass Hand(Action):\n    \"\"\"Wave.\"\"\"\n\n    policy = \"hands.wave\"\n\n"
        "    async def handle(self, ctx: Context) -> dict[str, bool]:\n        return {\"ok\": True}\n"
    )
    result = _python(new_project, "import app")
    assert result.returncode != 0
    assert "Unregistered policies: hands.wave" in result.stderr
    assert "@bast.policy" in result.stderr
    assert "panther create:policy" in result.stderr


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
    for kind, folder in (("model", "models"), ("policy", "policies"), ("action", "actions")):
        assert runner.invoke(main, [f"create:{kind}", "Thing"]).exit_code == 0
        file = new_project / folder / "thing.py"
        file.write_text("# edited")
        again = runner.invoke(main, [f"create:{kind}", "Thing"])
        assert again.exit_code != 0
        assert "already exists" in again.output
        assert file.read_text() == "# edited"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Ping", "ping"),  # one word is the verb alone: there is no noun to invent
        ("Order", "order"),
        ("ApproveOrder", "orders.approve"),
        ("ListOrders", "orders.list"),  # an already-plural noun is not pluralised again
        ("CreateOrderNote", "order_notes.create"),  # the OrderNote model's own plural, as its CRUD policies
        ("ListOrderItems", "order_items.list"),
        ("UpdateAddress", "addresses.update"),
        ("UpdateStatus", "statuses.update"),
        ("ListAnalysis", "analysises.list"),  # -is is singular, pluralised as an Analysis model's default
        ("ListNews", "news.list"),  # -s is taken as plural: a News model needs Meta.plural = "news" to match
    ],
)
def test_create_policy_names_the_noun_then_the_verb(new_project: Path, name: str, expected: str) -> None:
    result = runner.invoke(main, ["create:policy", name])
    assert result.exit_code == 0, result.output
    written = next(p for p in (new_project / "policies").iterdir() if p.name != "__init__.py")
    assert f'@policy("{expected}")' in written.read_text()


def test_create_action_names_its_policy_as_the_stub_does(new_project: Path) -> None:
    assert runner.invoke(main, ["create:action", "ApproveOrder"]).exit_code == 0
    assert 'policy = "orders.approve"' in (new_project / "actions" / "approve_order.py").read_text()
    assert '@policy("orders.approve")' in (new_project / "policies" / "approve_order.py").read_text()


@pytest.mark.parametrize(("name", "note"), [("ListOrders", "orders.list"), ("DeleteOrderNote", "order_notes.delete")])
def test_create_points_out_a_policy_that_is_also_a_model_operations(new_project: Path, name: str, note: str) -> None:
    result = runner.invoke(main, ["create:action", name])
    assert result.exit_code == 0, result.output
    assert f"NOTE: '{note}' is also the policy" in result.stderr


@pytest.mark.parametrize("name", ["ApproveOrder", "List"])  # a one-word name is never a model's policy
def test_create_says_nothing_for_a_policy_that_is_not_a_model_operations(new_project: Path, name: str) -> None:
    result = runner.invoke(main, ["create:policy", name])
    assert result.exit_code == 0, result.output
    assert "NOTE" not in result.stderr


@pytest.mark.parametrize("command", ["create:action", "create:policy"])
@pytest.mark.parametrize(
    "name", ["Public", "Authenticated", "DeliverInvitation", "ViewJobs", "StatusJob"]
)
def test_create_refuses_a_built_in_policy_name(new_project: Path, command: str, name: str) -> None:
    result = runner.invoke(main, [command, name])
    assert result.exit_code != 0
    assert "built-in policy" in result.output
    for folder in ("actions", "policies"):
        assert [p.name for p in (new_project / folder).iterdir()] in ([], ["__init__.py"])


@pytest.mark.parametrize("command", ["create:action", "create:policy"])
@pytest.mark.parametrize(
    ("name", "policy"),
    [
        ("InviteMember", "members.invite"),
        ("ManageMembers", "members.manage"),
        ("CreateApiKeys", "api_keys.create"),
        ("ManageApiKeys", "api_keys.manage"),
        ("AssignRoles", "roles.assign"),
        ("GrantRole", "roles.grant"),
    ],
)
def test_create_says_how_to_replace_a_policy_an_app_may_replace(
    new_project: Path, command: str, name: str, policy: str
) -> None:
    """A generated stub lets any signed-in caller through: it must not quietly take the place of "owner or admin"."""
    result = runner.invoke(main, [command, name])
    assert result.exit_code != 0
    assert f"{policy!r}, a policy Bast already has" in result.output
    assert f'@policy("{policy}")' in result.output
    for folder in ("actions", "policies"):
        assert [p.name for p in (new_project / folder).iterdir()] in ([], ["__init__.py"])


def test_the_cli_knows_every_built_in_policy() -> None:
    import bast.auth.policies  # noqa: F401  # each of these registers built-in policies
    import bast.jobs.actions  # noqa: F401
    import bast.jobs.events  # noqa: F401
    import bast.mail.job  # noqa: F401
    import bast.mcp.actions  # noqa: F401
    import bast.oauth.consent  # noqa: F401
    import bast.search.reindex  # noqa: F401
    import bast.ai.actions  # noqa: F401
    from bast.cli import _BUILT_IN_POLICIES, _REPLACEABLE_POLICIES  # pyright: ignore[reportPrivateUsage]
    from bast.policies import _BUILTINS, _DEFAULTS  # pyright: ignore[reportPrivateUsage]

    assert _BUILT_IN_POLICIES == set(_BUILTINS)
    # `ai_limits.set` denies everyone until the app writes it, so generating it takes nothing away.
    assert _REPLACEABLE_POLICIES == set(_DEFAULTS) - {"ai_limits.set"}


def test_create_rejects_unusable_names(new_project: Path) -> None:
    for bad in ("Action", "Model", "9lives", "a.b"):
        assert runner.invoke(main, ["create:action", bad]).exit_code != 0
    assert list((new_project / "actions").iterdir()) == [new_project / "actions" / "__init__.py"]


def test_generated_project_passes_pyright(new_project: Path) -> None:
    (new_project / "config" / "app.py").write_text('features: list[str] = ["database"]\n')
    for kind in ("model", "action"):
        assert runner.invoke(main, [f"create:{kind}", "ApproveOrder"]).exit_code == 0
    (new_project / "pyrightconfig.json").write_text('{"typeCheckingMode": "strict", "pythonVersion": "3.12"}')
    found = shutil.which("pyright", path=str(Path(sys.executable).parent)) or shutil.which("pyright")
    if found is None:
        pytest.skip("pyright is not installed")
    result = subprocess.run(
        [found, "--pythonpath", sys.executable, str(new_project)],
        cwd=new_project,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 errors" in result.stdout


MAILER_NAMES = [("Postmark", "postmark", "PostmarkTransport"), ("sendgrid-eu", "sendgrid_eu", "SendgridEuTransport")]


@pytest.mark.parametrize(("name", "snake", "class_name"), MAILER_NAMES)
def test_create_mailer_writes_transport_and_contract_test(new_project: Path, name: str, snake: str, class_name: str) -> None:
    result = runner.invoke(main, ["create:mailer", name])
    assert result.exit_code == 0, result.output
    assert f"mailers/{snake}.py" in result.output
    assert f"tests/test_{snake}_mailer.py" in result.output
    transport = (new_project / "mailers" / f"{snake}.py").read_text()
    assert f"class {class_name}" in transport
    assert f"def make_{snake}_transport(options" in transport
    assert f'register_transport("{snake}", make_{snake}_transport)' in transport
    assert "bast.mail.transports" in transport  # the entry-point way
    assert "TODO" in transport
    test = (new_project / "tests" / f"test_{snake}_mailer.py").read_text()
    assert "TransportContract" in test
    assert (new_project / "mailers" / "__init__.py").is_file()


def test_create_mailer_refuses_overwrite(new_project: Path) -> None:
    assert runner.invoke(main, ["create:mailer", "Postmark"]).exit_code == 0
    for relative in ("mailers/postmark.py", "tests/test_postmark_mailer.py"):
        (new_project / relative).write_text("# edited")
    again = runner.invoke(main, ["create:mailer", "Postmark"])
    assert again.exit_code != 0
    assert "already exists" in again.output
    for relative in ("mailers/postmark.py", "tests/test_postmark_mailer.py"):
        assert (new_project / relative).read_text() == "# edited"


def test_create_mailer_writes_nothing_when_only_the_test_exists(new_project: Path) -> None:
    (new_project / "tests" / "test_postmark_mailer.py").write_text("# mine")
    assert runner.invoke(main, ["create:mailer", "Postmark"]).exit_code != 0
    assert not (new_project / "mailers" / "postmark.py").exists()


@pytest.mark.parametrize("bad", ["memory", "smtp", "9mail", "a.b"])
def test_create_mailer_rejects_unusable_names(new_project: Path, bad: str) -> None:
    assert runner.invoke(main, ["create:mailer", bad]).exit_code != 0
    assert not (new_project / "mailers").exists()


def test_the_generated_mailer_test_passes_as_generated(new_project: Path) -> None:
    assert runner.invoke(main, ["create:mailer", "Postmark"]).exit_code == 0
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_postmark_mailer.py"],
        cwd=new_project,
        env={"PATH": "/usr/bin:/bin", "HOME": str(new_project)},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "passed" in done.stdout


def test_the_generated_mailer_test_passes_under_plain_pytest(new_project: Path) -> None:
    """`pytest` (the script, not `python -m pytest`, which puts the working directory on sys.path):
    the project must be importable from the test through pytest's rootdir handling."""
    found = shutil.which("pytest", path=str(Path(sys.executable).parent))
    if found is None:
        pytest.skip("the pytest script is not installed beside this Python")
    assert (new_project / "tests" / "__init__.py").read_text() == ""
    assert runner.invoke(main, ["create:mailer", "Postmark"]).exit_code == 0
    assert (new_project / "tests" / "__init__.py").read_text() == ""
    done = subprocess.run(
        [found, "-q", "-p", "no:cacheprovider", "tests/test_postmark_mailer.py"],
        cwd=new_project,
        env={"PATH": "/usr/bin:/bin", "HOME": str(new_project)},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "passed" in done.stdout


def test_create_mailer_keeps_an_existing_tests_init(new_project: Path) -> None:
    (new_project / "tests").mkdir(exist_ok=True)
    (new_project / "tests" / "__init__.py").write_text("# mine\n")
    assert runner.invoke(main, ["create:mailer", "Postmark"]).exit_code == 0
    assert (new_project / "tests" / "__init__.py").read_text() == "# mine\n"


# --- pages (`panther new --pages`, `--sign-in`, `create:view`) -------------------------------------------------


def test_new_with_pages_serves_its_home_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["new", "site", "--pages"])
    assert result.exit_code == 0, result.output
    root = tmp_path / "site"
    for name in ("views/__init__.py", "views/home.py", "templates/base.html", "templates/home.html", "static/app.css"):
        assert (root / name).is_file(), name
    assert 'features: list[str] = ["views"]' in (root / "config" / "app.py").read_text()
    assert '"views"]' in (root / "app.py").read_text()
    checks = (
        'r = client.get("/"); print(r.status_code, "It works" in r.text, "/static/app." in r.text);'
        ' print(client.get("/static/app.css").status_code)'
    )
    served = _python(root, SERVE.format(checks=checks))
    assert served.returncode == 0, served.stderr
    assert served.stdout.split() == ["200", "True", "True", "200"]


def test_new_with_sign_in_turns_on_auth_and_a_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["new", "site", "--sign-in"])
    assert result.exit_code == 0, result.output
    root = tmp_path / "site"
    assert 'features: list[str] = ["database", "auth", "views"]' in (root / "config" / "app.py").read_text()
    assert re.search(r"^DATABASE_URL=sqlite\+aiosqlite:///app\.db$", (root / ".env").read_text(), re.M)
    assert re.search(r"^# DATABASE_URL=$", (root / ".env.example").read_text(), re.M)
    assert "csrf_field()" in (root / "templates" / "home.html").read_text()
    checks = 'r = client.get("/sign-in"); print(r.status_code, "Sign in" in r.text)'
    served = _python(root, SERVE.format(checks=checks))
    assert served.returncode == 0, served.stderr
    assert served.stdout.split() == ["200", "True"]


def test_create_view_writes_a_page_and_its_template(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(main, ["new", "site", "--pages"]).exit_code == 0
    monkeypatch.chdir(tmp_path / "site")
    result = runner.invoke(main, ["create:view", "OrderHistory"])
    assert result.exit_code == 0, result.output
    root = tmp_path / "site"
    assert '@page("/order-history")' in (root / "views" / "order_history.py").read_text()
    assert "Order history" in (root / "views" / "order_history.py").read_text()
    assert (root / "templates" / "order_history.html").is_file()
    assert "WARNING" not in result.output and "NOTE" not in result.output
    served = _python(root, SERVE.format(checks='r = client.get("/order-history"); print(r.status_code, "Order history" in r.text)'))
    assert served.returncode == 0, served.stderr
    assert served.stdout.split() == ["200", "True"]
    again = runner.invoke(main, ["create:view", "OrderHistory"])
    assert again.exit_code != 0
    assert "already exists" in again.output


def test_create_view_points_out_what_is_missing(new_project: Path) -> None:
    result = runner.invoke(main, ["create:view", "about"])
    assert result.exit_code == 0, result.output
    assert "'views' feature is off" in result.output
    assert 'add "views" to modules in app.py' in result.output
    assert "templates/base.html" in result.output


NOTIFICATION_NAMES = [("InvoicePaid", "invoice_paid"), ("order-shipped", "order_shipped")]


def test_new_project_lists_the_notifications_package_and_creates_it(new_project: Path) -> None:
    app_text = (new_project / "app.py").read_text()
    assert 'modules=["models", "policies", "actions", "notifications"]' in app_text
    assert "notifications" in app_text.split("Bast(")[0]  # the docstring says so
    assert (new_project / "notifications" / "__init__.py").read_text() == ""


@pytest.mark.parametrize(("name", "snake"), NOTIFICATION_NAMES)
def test_create_notification_writes_a_notification_with_both_channels(new_project: Path, name: str, snake: str) -> None:
    (new_project / "config" / "app.py").write_text('features: list[str] = ["database", "auth", "notifications", "mail"]\n')
    result = runner.invoke(main, ["create:notification", name])
    assert result.exit_code == 0, result.output
    assert f"notifications/{snake}.py" in result.output
    assert "WARNING" not in result.output
    assert (new_project / "notifications" / "__init__.py").is_file()
    checked = _python(
        new_project,
        f"import notifications.{snake} as m\n"
        "from bast.notifications import Notification\n"
        "cls = [c for c in vars(m).values() if isinstance(c, type) and issubclass(c, Notification) and c is not Notification]\n"
        "assert len(cls) == 1, cls\n"
        "print(cls[0].channels, cls[0].kind)",
    )
    assert checked.returncode == 0, checked.stderr
    assert checked.stdout.strip() == f"('mail', 'in_app') {snake}"


def test_create_notification_refuses_to_overwrite(new_project: Path) -> None:
    assert runner.invoke(main, ["create:notification", "InvoicePaid"]).exit_code == 0
    path = new_project / "notifications" / "invoice_paid.py"
    path.write_text("# edited")
    again = runner.invoke(main, ["create:notification", "InvoicePaid"])
    assert again.exit_code != 0
    assert "already exists" in again.output
    assert path.read_text() == "# edited"


@pytest.mark.parametrize("bad", ["9notice", "a.b", "notification"])
def test_create_notification_rejects_unusable_names(new_project: Path, bad: str) -> None:
    assert runner.invoke(main, ["create:notification", bad]).exit_code != 0
    assert not (new_project / "notifications" / f"{bad}.py").exists()


def test_create_notification_warns_about_features_that_are_off(new_project: Path) -> None:
    result = runner.invoke(main, ["create:notification", "InvoicePaid"])
    assert result.exit_code == 0, result.output
    assert "'notifications' feature is off" in result.output
    assert "'mail' feature is off" in result.output
    (new_project / "config" / "app.py").write_text('features: list[str] = ["database", "auth", "notifications", "mail"]\n')
    _purge_project_modules()
    quiet = runner.invoke(main, ["create:notification", "OrderShipped"])
    assert quiet.exit_code == 0, quiet.output
    assert "WARNING" not in quiet.output


def test_create_notification_warns_when_the_app_does_not_list_the_package(new_project: Path) -> None:
    (new_project / "config" / "app.py").write_text('features: list[str] = ["database", "auth", "notifications", "mail"]\n')
    app_file = new_project / "app.py"
    app_file.write_text(app_file.read_text().replace(', "notifications"', ""))
    result = runner.invoke(main, ["create:notification", "InvoicePaid"])
    assert result.exit_code == 0, result.output
    assert "WARNING" in result.output
    assert "app.py" in result.output and '"notifications"' in result.output and "modules" in result.output


def _start_command(root: Path) -> subprocess.CompletedProcess[str]:
    return _python(root, "from starlette.testclient import TestClient\nfrom app import app\nwith TestClient(app): print('started')")


def test_a_mail_notification_stops_startup_while_mail_is_off_and_starts_with_it_on(new_project: Path) -> None:
    (new_project / ".env").write_text(
        (new_project / ".env").read_text() + "\nDATABASE_URL=sqlite+aiosqlite:///app.db\n"
    )
    config = new_project / "config" / "app.py"
    config.write_text('features: list[str] = ["database", "auth", "notifications"]\n')
    assert runner.invoke(main, ["create:notification", "InvoicePaid"]).exit_code == 0
    refused = _start_command(new_project)
    assert refused.returncode != 0
    assert "InvoicePaid sends mail but the 'mail' feature is off" in refused.stderr
    config.write_text('features: list[str] = ["database", "auth", "notifications", "mail"]\n')
    started = _start_command(new_project)
    assert started.returncode == 0, started.stderr
    assert started.stdout.strip() == "started"


def test_create_notification_accepts_names_only_other_templates_import(new_project: Path) -> None:
    assert runner.invoke(main, ["create:notification", "Model"]).exit_code == 0
    assert (new_project / "notifications" / "model.py").is_file()
    assert runner.invoke(main, ["create:notification", "MailContent"]).exit_code != 0


def test_create_notification_ignores_a_commented_out_modules_line(new_project: Path) -> None:
    (new_project / "config" / "app.py").write_text('features: list[str] = ["database", "auth", "notifications", "mail"]\n')
    app_file = new_project / "app.py"
    app_file.write_text(
        app_file.read_text().replace(
            'modules=["models", "policies", "actions", "notifications"]', 'modules=["models", "policies", "actions"]'
        )
        + '\n# Bast(modules=["models", "notifications"])\n'
    )
    result = runner.invoke(main, ["create:notification", "InvoicePaid"])
    assert result.exit_code == 0, result.output
    assert 'does not list "notifications"' in result.output


def test_no_committed_env_example_sets_app_env() -> None:
    # `.env.example` is the template for every environment, deployments too: `APP_ENV=local` there would skip the
    # sign-in protections check wherever it is copied (17tnw2bv6un). Only a developer's own `.env` says local.
    repo = Path(__file__).resolve().parent.parent
    examples = [*repo.glob("examples/*/.env.example"), repo / "src/bast/templates/project/env.example.tmpl"]
    assert len(examples) >= 3
    setting = [str(path) for path in examples if re.search(r"^\s*APP_ENV\s*=", path.read_text(), re.M)]
    assert setting == []
