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
    # Each `apt-get install` up to the end of its command (`&&`, `;` or an unescaped line end).
    installs = re.findall(r"apt-get install\b((?:[^\\\n&;]|\\\n)*)", dockerfile)
    assert installs, "no `apt-get install` line found in the runner Dockerfile"
    words = {word for command in installs for word in command.replace("\\\n", " ").split()}
    packages = {word for word in words if not word.startswith("-")}
    assert "git" in packages, packages
