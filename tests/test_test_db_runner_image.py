"""`scripts/test-db test` runs the suite in an image that has `git` (ticket 17tnw2bq75d).

Some tests build a throwaway repository with the real `git` (the bench ladder's `tree_dirty` check, the
docs reminder reading `git diff` output). CI's runners have git; the local runner image did not, so those
tests failed on every local database run with `FileNotFoundError: 'git'`."""

import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "test-db"


def _runner_dockerfile() -> str:
    text = SCRIPT.read_text()
    match = re.search(r"<<'DOCKERFILE'\n(.*?)\nDOCKERFILE\n", text, re.DOTALL)
    assert match, "scripts/test-db no longer builds its runner image from an inline Dockerfile"
    return match.group(1)


def test_runner_image_installs_git() -> None:
    dockerfile = _runner_dockerfile()
    installs = re.findall(r"apt-get install -y --no-install-recommends ((?:[^\\\n&]|\\\n)+)", dockerfile)
    packages = {name for line in installs for name in line.replace("\\\n", " ").split()}
    assert "git" in packages, packages
