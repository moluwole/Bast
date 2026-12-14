"""TEMPORARY (17tnw2btcnk): the spread of validation CPU time on a CI runner. Removed before review."""

import statistics
import time
import warnings

from graphql import build_schema, parse, specified_rules

from bast._graphql_shape import validate_document

SCHEMA = build_schema("type Query { " + " ".join(f"field_number_{i}: Int" for i in range(100)) + " }")


def spread(count: int, runs: int = 30) -> str:
    document = parse("{ " + " ".join(f"fieldnumbe{i}" for i in range(count)) + " }")
    seconds = []
    for _ in range(runs):
        started = time.thread_time()
        validate_document(SCHEMA, document, tuple(specified_rules), hide_suggestions=True)
        seconds.append(time.thread_time() - started)
    seconds.sort()
    return (
        f"n={count} min={seconds[0] * 1e3:.1f} p50={statistics.median(seconds) * 1e3:.1f} "
        f"max={seconds[-1] * 1e3:.1f} ms; best-of-3 windows: "
        + ",".join(f"{min(seconds[i:i + 3]) * 1e3:.0f}" for i in range(0, runs, 3))
    )


def test_probe_validation_spread() -> None:
    warnings.warn("PROBE " + spread(999) + " | " + spread(596), stacklevel=1)
