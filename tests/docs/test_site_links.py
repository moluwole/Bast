"""Links in the docs site that leave `docs/` must be absolute GitHub URLs.

A relative link such as `../examples/shop` works when the Markdown is read on GitHub but points
nowhere on bast.readthedocs.io. The strict site build catches links to missing `.md` pages, not
links to folders or other files, so this test checks every page.
"""

import re
from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs"
LEAVES_DOCS = re.compile(r"\]\(\.\./[^)]*\)")


def test_no_relative_link_leaves_docs() -> None:
    offending = [
        f"{page.relative_to(DOCS)}:{number}: {match}"
        for page in sorted(DOCS.rglob("*.md"))
        for number, line in enumerate(page.read_text(encoding="utf-8").splitlines(), start=1)
        for match in LEAVES_DOCS.findall(line)
    ]
    assert offending == []
