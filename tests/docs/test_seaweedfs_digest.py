"""The SeaweedFS test image is pinned by digest in `scripts/test-s3` and shown in two docs pages.

A bump that updates only one of them leaves the docs describing a different server from the one CI
runs, so every digest in the docs must equal the script's single one.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "test-s3"
DOCS = [ROOT / "docs" / "features" / "storage.md", ROOT / "docs" / "how-to" / "s3.md"]
REFERENCE = re.compile(r"chrislusf/seaweedfs@sha256:([0-9a-f]{64})")


def digests(text: str) -> list[str]:
    return REFERENCE.findall(text)


def check(script_text: str, docs: dict[str, str]) -> list[str]:
    """What is wrong: the script must pin exactly one digest and each page must mention only that one."""
    pinned = digests(script_text)
    if len(pinned) != 1:
        return [f"scripts/test-s3 pins {len(pinned)} digests, expected exactly 1"]
    problems: list[str] = []
    for name, text in docs.items():
        found = digests(text)
        if not found:
            problems.append(f"{name} has no digest reference")
        problems += [f"{name} has {d}, the script pins {pinned[0]}" for d in found if d != pinned[0]]
    return problems


def test_the_docs_pin_the_same_seaweedfs_digest_as_the_script() -> None:
    docs = {str(p.relative_to(ROOT)): p.read_text(encoding="utf-8") for p in DOCS}
    assert check(SCRIPT.read_text(encoding="utf-8"), docs) == []


def test_a_docs_digest_that_differs_from_the_script_is_reported() -> None:
    script = "image=chrislusf/seaweedfs@sha256:" + "a" * 64
    stale = "docker run chrislusf/seaweedfs@sha256:" + "b" * 64
    assert check(script, {"docs/x.md": stale}) == [f"docs/x.md has {'b' * 64}, the script pins {'a' * 64}"]


def test_a_script_with_two_digests_is_reported() -> None:
    twice = "chrislusf/seaweedfs@sha256:" + "a" * 64 + " chrislusf/seaweedfs@sha256:" + "a" * 64
    assert check(twice, {}) == ["scripts/test-s3 pins 2 digests, expected exactly 1"]
