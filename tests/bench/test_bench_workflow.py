""".github/workflows/bench.yml: the `retry` job re-measures the very shards the `shard` job measures."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "bench.yml"


def test_retry_legs_match_the_shard_legs() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    shard, retry = (jobs[name]["strategy"]["matrix"]["include"] for name in ("shard", "retry"))
    assert shard == retry  # a shard missing from `retry` would never get a second attempt


def test_ladder_waits_for_both() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert set(jobs["ladder"]["needs"]) == {"shard", "retry"}
