"""Resolving uploads, and so the pipeline, loads neither the multipart parser nor Starlette: `media_type`, which
`Accept` compares by, lives in the kernel module `bast.uploads.upload` (see tests/architecture/test_layers.py)."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["bast.uploads.resolve", "bast.pipeline"])
def test_importing_leaves_the_multipart_parser_and_starlette_unloaded(module: str) -> None:
    script = (
        f"import sys, {module}\n"
        "loaded = [m for m in ('bast.uploads.multipart', 'bast.body_limit', 'starlette') if m in sys.modules]\n"
        "print(','.join(loaded))"
    )
    run = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert run.stdout.strip() == ""
