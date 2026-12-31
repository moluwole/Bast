"""The release workflow's guarantees: pinned actions, least privilege, and publishing only from a tag
(PyPI) or by hand (TestPyPI), never from a pull request.

`id-token: write` lets a job mint an OIDC token that PyPI's Trusted Publishing exchanges for an upload
credential, so only the two publish jobs may have it, each behind its protected environment.
"""

import importlib.util
import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
PINNED = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    # YAML 1.1 reads the bare key `on` as True.
    if True in data:
        data["on"] = data.pop(True)
    return data


def _release() -> dict[str, Any]:
    return _load(WORKFLOWS / "release.yml")


def _uses(workflow: dict[str, Any]) -> list[str]:
    return [step["uses"] for job in workflow["jobs"].values() for step in job.get("steps", []) if "uses" in step]


def test_every_action_in_every_workflow_is_pinned_to_a_commit() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for uses in _uses(_load(path)):
            assert PINNED.fullmatch(uses), f"{path.name}: {uses} is not pinned to a full commit SHA"


def test_the_triggers() -> None:
    on = _release()["on"]
    assert set(on) == {"pull_request", "push", "workflow_dispatch"}
    assert on["push"] == {"tags": ["v[0-9]*"]}


def test_the_default_token_is_read_only() -> None:
    workflow = _release()
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        if name.startswith("publish-"):
            continue
        assert job.get("permissions", {"contents": "read"}) == {"contents": "read"}, name


def test_only_the_publish_jobs_get_an_oidc_token() -> None:
    jobs = _release()["jobs"]
    publishing = {name for name, job in jobs.items() if job.get("permissions", {}).get("id-token") == "write"}
    assert publishing == {"publish-pypi", "publish-testpypi"}
    for name in publishing:
        assert jobs[name]["permissions"] == {"id-token": "write"}


def test_pypi_publishes_only_from_a_version_tag_through_its_environment() -> None:
    job = _release()["jobs"]["publish-pypi"]
    assert job["environment"]["name"] == "pypi"
    assert job["environment"]["url"].startswith("https://pypi.org/project/Bast/")
    assert "github.event_name == 'push'" in job["if"]
    assert "startsWith(github.ref, 'refs/tags/v')" in job["if"]
    assert {"build", "smoke"} <= set(job["needs"])
    step = next(s for s in job["steps"] if "gh-action-pypi-publish" in s.get("uses", ""))
    assert "repository-url" not in step.get("with", {})
    assert "password" not in step.get("with", {})


def test_testpypi_publishes_only_by_hand_through_its_environment() -> None:
    job = _release()["jobs"]["publish-testpypi"]
    assert job["environment"]["name"] == "testpypi"
    assert job["if"] == "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'"
    assert {"build", "smoke"} <= set(job["needs"])
    step = next(s for s in job["steps"] if "gh-action-pypi-publish" in s.get("uses", ""))
    assert step["with"]["repository-url"] == "https://test.pypi.org/legacy/"
    assert "password" not in step["with"]


def test_no_job_reads_a_secret() -> None:
    """Trusted Publishing needs no token: nothing in the workflow refers to `secrets.`."""
    assert "secrets." not in (WORKFLOWS / "release.yml").read_text(encoding="utf-8")


def test_checkouts_do_not_keep_the_token() -> None:
    workflow = _release()
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False


def test_the_publish_jobs_do_not_check_out_or_build() -> None:
    """They upload exactly the artifact `build` made and `smoke` tested; no repository code runs next to the OIDC token."""
    jobs = _release()["jobs"]
    for name in ("publish-pypi", "publish-testpypi"):
        for step in jobs[name]["steps"]:
            assert "run" not in step, name
            assert not step.get("uses", "").startswith(("actions/checkout@", "astral-sh/setup-uv@")), name


def _steps(job: str) -> list[dict[str, Any]]:
    return _release()["jobs"][job]["steps"]


def test_a_tag_must_name_the_version_and_point_at_main() -> None:
    """The guard before an upload: on a push, `build` refuses a tag that is not `v` + the version, or a commit not on main."""
    guards = [s for s in _steps("build") if s.get("if") == "github.event_name == 'push'"]
    assert len(guards) == 1
    script = guards[0]["run"]
    assert '"$GITHUB_REF_NAME" != "v$VERSION"' in script
    assert 'git merge-base --is-ancestor "$GITHUB_SHA" origin/main' in script
    assert _release()["jobs"]["build"]["steps"][0]["with"]["fetch-depth"] == 0


def test_the_build_backend_is_installed_by_hash() -> None:
    builds = [s["run"] for s in _steps("build") if "uv build" in s.get("run", "")]
    assert len(builds) == 1
    assert "--build-constraints .github/build-constraints.txt --require-hashes" in builds[0]


def test_twine_runs_from_the_lockfile() -> None:
    checks = [s["run"] for s in _steps("build") if "twine" in s.get("run", "")]
    assert checks == ["uv run --locked --only-group release twine check --strict dist/*"]


def test_no_job_uses_a_cache() -> None:
    """A cache written by another run (a pull request's, say) must not feed a release build."""
    for job in _release()["jobs"].values():
        for step in job.get("steps", []):
            if step.get("uses", "").startswith("astral-sh/setup-uv@"):
                assert step["with"]["enable-cache"] is False


def test_no_run_script_interpolates_an_expression() -> None:
    """Values reach scripts through `env:`, never `${{ }}` inside `run:`, so no value is read as shell code."""
    for job in _release()["jobs"].values():
        for step in job.get("steps", []):
            assert "${{" not in step.get("run", "")


def test_attestations_are_left_on() -> None:
    for name in ("publish-pypi", "publish-testpypi"):
        for step in _steps(name):
            assert "attestations" not in step.get("with", {}), name


def test_only_a_pull_request_run_can_be_cancelled() -> None:
    assert _release()["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


def _ci_plan_pythons() -> tuple[str, ...]:
    """The Pythons CI tests, read from scripts/ci_plan.py (loaded by path: `scripts` is not a package)."""
    path = ROOT / "scripts" / "ci_plan.py"
    spec = importlib.util.spec_from_file_location("ci_plan", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.PYTHONS)


def test_the_smoke_job_is_one_job_with_no_matrix() -> None:
    assert "strategy" not in _release()["jobs"]["smoke"]


def test_the_smoke_job_runs_the_smoke_script_on_the_installed_wheel() -> None:
    steps = _steps("smoke")
    installs = [s["run"] for s in steps if "uv pip install" in s.get("run", "")]
    assert len(installs) == 1 and '"${wheels[0]}[sqlite,testing]"' in installs[0]
    smokes = [s["run"] for s in steps if "smoke_wheel.py" in s.get("run", "")]
    assert len(smokes) == 1
    assert '"$VENV/bin/python" "$GITHUB_WORKSPACE/scripts/smoke_wheel.py" "$VERSION"' in smokes[0]


def test_the_smoke_job_loops_over_every_python_ci_tests() -> None:
    """Each Python gets its own clean venv outside the checkout, its own install and its own smoke run."""
    pythons = _ci_plan_pythons()
    assert pythons == ("3.12", "3.13", "3.14")
    script = "\n".join(s["run"] for s in _steps("smoke") if "run" in s)
    loop = re.search(r"for \w+ in ([\d. ]+)[;\n]", script)
    assert loop is not None
    assert tuple(loop.group(1).split()) == pythons
    assert script.count("uv venv") == 1 and script.count("uv pip install") == 1
    envs = [s.get("env", {}) for s in _steps("smoke") if "uv venv" in s.get("run", "")]
    assert envs[0]["VENV_ROOT"] == "${{ runner.temp }}", "the venvs must live outside the checkout"
    assert 'smoke-venv-$python"' in script, "each Python gets its own venv"


def test_the_release_dry_run_runs_only_when_the_package_changes() -> None:
    paths = _release()["on"]["pull_request"]["paths"]
    assert "src/**" in paths and "pyproject.toml" in paths
    assert ".github/workflows/release.yml" in paths
    assert "paths-ignore" not in _release()["on"]["pull_request"]
