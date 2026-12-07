"""Every image `panther docker` writes is pinned by digest, with its tag kept for the reader.

`scripts/docker-digests` refreshes the digests; a reference without a tag or a digest fails here. The
SeaweedFS image must be the one CI's S3 tests run (`scripts/test-s3`).
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "src" / "bast" / "templates" / "docker"
PINNED = re.compile(r"^[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}$")
# An image reference: after `FROM`, `--from=` or `image:`.
REFERENCE = re.compile(r"(?:^FROM\s+|--from=|^\s*image:\s*)(\S+)", re.MULTILINE)


def references() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted(TEMPLATES.rglob("*")):
        if path.is_file():
            found[str(path.relative_to(ROOT))] = REFERENCE.findall(path.read_text(encoding="utf-8"))
    return found


def test_the_templates_name_images() -> None:
    every = [image for images in references().values() for image in images]
    assert any(image.startswith("python:") for image in every)
    assert any(image.startswith("ghcr.io/astral-sh/uv:") for image in every)
    assert any(image.startswith("chrislusf/seaweedfs:") for image in every)


def test_every_image_is_pinned_by_digest_with_its_tag() -> None:
    stages = {"build"}  # `COPY --from=build` names a stage, not an image
    loose = [
        f"{name}: {image}"
        for name, images in references().items()
        for image in images
        if image not in stages and not PINNED.match(image)
    ]
    assert loose == []


def test_seaweedfs_is_the_image_ci_runs() -> None:
    script = (ROOT / "scripts" / "test-s3").read_text(encoding="utf-8")
    (digest,) = re.findall(r"chrislusf/seaweedfs@(sha256:[0-9a-f]{64})", script)
    seaweedfs = {image for images in references().values() for image in images if image.startswith("chrislusf/seaweedfs:")}
    assert seaweedfs
    assert all(image.endswith("@" + digest) for image in seaweedfs), seaweedfs
