"""Links in the docs site that leave `docs/` must be absolute GitHub URLs.

A relative link such as `../examples/shop` works when the Markdown is read on GitHub but points
nowhere on bast.readthedocs.io. The strict site build catches links to missing `.md` pages, not
links to folders or other files, so this test checks every page. Relative links between pages
(`../quickstart.md` from `docs/reference/`) stay inside `docs/` and are fine.
"""

import re
from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs"
RELATIVE_LINK = re.compile(r"\]\((\.\./[^)#\s]*)")


def _links_leaving_docs() -> list[str]:
    leaving: list[str] = []
    for page in sorted(DOCS.rglob("*.md")):
        for number, line in enumerate(page.read_text(encoding="utf-8").splitlines(), start=1):
            for target in RELATIVE_LINK.findall(line):
                if not (page.parent / target).resolve().is_relative_to(DOCS):
                    leaving.append(f"{page.relative_to(DOCS)}:{number}: {target}")
    return leaving


def test_no_relative_link_leaves_docs() -> None:
    assert _links_leaving_docs() == []
