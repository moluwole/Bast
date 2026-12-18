"""Every workflow cancels a pull request's superseded runs, and only those.

A newer push to a pull request cancels its older run, so runs do not queue behind each other for the
repository's runners. A running push, tag, schedule or manual run is never cancelled: `cancel-in-progress` is
true only when the event is a pull request.
"""

from pathlib import Path
from typing import Any, cast

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
FILES = sorted(WORKFLOWS.glob("*.yml"))


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return cast("dict[str, Any]", data)


def test_there_are_workflows_to_check() -> None:
    assert {path.name for path in FILES} >= {"ci.yml", "release.yml", "bench.yml", "oldest-databases.yml"}


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_a_pull_request_run_replaces_its_older_one(path: Path) -> None:
    concurrency = _load(path).get("concurrency")
    assert isinstance(concurrency, dict), f"{path.name} has no top-level concurrency"
    assert "github.event.pull_request.number" in concurrency["group"]


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_only_a_pull_request_run_is_cancelled(path: Path) -> None:
    concurrency = _load(path).get("concurrency")
    assert isinstance(concurrency, dict), f"{path.name} has no top-level concurrency"
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
