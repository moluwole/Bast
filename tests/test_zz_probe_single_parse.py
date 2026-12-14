"""TEMPORARY probe for 17tnw2btcvu: CI timings of the late syntax errors. Removed before review."""

import os
import platform
import statistics

import httpx
import pytest

from tests.test_graphql_single_parse import LATE_ERRORS, error_of, http, loop_seconds  # noqa: F401

__all__ = ["http"]


@pytest.mark.parametrize("name", sorted(LATE_ERRORS))
async def test_probe(http: httpx.AsyncClient, name: str) -> None:  # noqa: F811
    query = LATE_ERRORS[name]
    await error_of(http, query)
    runs = [await loop_seconds(lambda: error_of(http, query)) for _ in range(30)]
    best10 = [min(runs[i : i + 10]) for i in (0, 10, 20)]
    line = (
        f"| {os.environ.get('GITHUB_JOB', '?')} | {platform.python_version()} | {name} | "
        f"{min(runs) * 1000:.1f} | {statistics.median(runs) * 1000:.1f} | {max(runs) * 1000:.1f} | "
        f"{' / '.join(f'{b * 1000:.1f}' for b in best10)} |\n"
    )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as out:
            out.write(line)
    print(line)
