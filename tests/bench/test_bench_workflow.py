""".github/workflows/bench.yml: `triage` picks the shards the `retry` job measures once more, from the shards' own
results, and `ladder` gates on both attempts."""

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from bench.ladder import report

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "bench.yml"


def _jobs() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]


def _step(job: str, name: str) -> dict[str, Any]:
    return next(step for step in _jobs()[job]["steps"] if step.get("name") == name)


def test_each_shard_names_itself_in_its_artifact() -> None:
    write = _step("shard", "Name the shard")
    assert write["env"] == {"NAME": "${{ matrix.name }}", "ID": "${{ matrix.id }}", "ARGS": "${{ matrix.args }}"}
    assert "shard.json" in write["run"]
    assert "shard.json" in _step("shard", "Upload the shard's results")["with"]["path"]


def test_retry_legs_can_only_come_from_the_shards_results() -> None:
    jobs = _jobs()
    # no list of its own (and an empty one if triage died before writing its outputs)
    assert jobs["retry"]["strategy"]["matrix"] == """${{ fromJSON(needs.triage.outputs.matrix || '{"include": []}') }}"""
    assert set(jobs["retry"]["needs"]) == {"shard", "triage"}
    assert jobs["retry"]["if"] == "${{ !cancelled() && needs.triage.outputs.any == 'true' }}"
    assert jobs["triage"]["if"] == "${{ !cancelled() }}"  # after a failed shard the others may still need a retry
    assert jobs["triage"]["needs"] == "shard"
    triage = _step("triage", "Pick the shards to measure once more")
    assert "bench.ladder.report triage" in triage["run"] and "GITHUB_OUTPUT" in triage["run"]
    assert jobs["triage"]["outputs"]["matrix"] == "${{ steps.triage.outputs.matrix }}"


def test_ladder_waits_for_every_job() -> None:
    assert set(_jobs()["ladder"]["needs"]) == {"shard", "triage", "retry"}


def test_ladder_joins_only_the_retries_triage_asked_for() -> None:
    join = _step("ladder", "Join the second attempts")
    assert join["env"]["LEGS"] == "${{ needs.triage.outputs.ids }}"
    assert "$LEGS" in join["run"]


def test_ladder_gates_on_both_attempts_and_flags_slow_runners() -> None:
    compare = _step("ladder", "Compare Bast with the baseline")["run"]
    assert "--retry" in compare and "GITHUB_STEP_SUMMARY" in compare
    assert "^SLOW-RUNNER " in compare and "::warning" in compare


def _finished(**env: str) -> int:
    script = _step("ladder", "Every shard finished")["run"]
    return subprocess.run(["bash", "-c", script], env={**os.environ, **env}, capture_output=True).returncode


@pytest.mark.parametrize(
    ("shards", "triage", "retries", "any_", "code"),
    [
        ("success", "success", "skipped", "false", 0),  # a clean run: 5 shards, triage, ladder
        ("success", "success", "success", "true", 0),
        ("success", "success", "skipped", "true", 1),  # triage asked for a second attempt that never ran
        ("success", "success", "failure", "true", 1),
        ("success", "failure", "skipped", "", 1),
        ("failure", "success", "skipped", "false", 1),
    ],
)
def test_every_shard_finished(shards: str, triage: str, retries: str, any_: str, code: int) -> None:
    assert _finished(SHARDS=shards, TRIAGE=triage, RETRIES=retries, ANY=any_) == code


def test_the_documented_thresholds_are_the_code_s() -> None:
    header = " ".join(line.lstrip("# ") for line in WORKFLOW.read_text().splitlines() if line.startswith("#"))
    assert f"below {report.SLOW_RUNNER:g} of its reference rate" in header
    assert f"the drop is at most {report.SLOW_RUNNER_DROP:.0%}" in header
