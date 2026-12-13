"""Fail when the docs site's copy of the upgrade guide drifts from UPGRADE.md.

docs/project/upgrading.md carries UPGRADE.md's release sections word for word, as a copy: the site cannot
include UPGRADE.md, whose links are relative to the repository root. CI (the ``docs`` job) runs::

    uv run python scripts/check_upgrade_copy.py

Each section in ``SHARED`` (its whole text, down to the next ``## `` heading) must be the same in both
files once the two known differences are normalised away:

- **Links.** UPGRADE.md's ``](docs/project/X)`` is the page's ``](X)``, and ``](docs/X)`` is ``](../X)``.
- **Indentation in lists.** A block nested in a list item (a later paragraph, a code block, a nested
  list) is indented by 4 spaces on the page, as the site's Markdown needs, and often by the marker's width
  (2 for ``- ``) in UPGRADE.md. Lines in a list item lose their leading spaces before the comparison; in a
  code block nested in an item only the fence's own indentation goes, so the code's indentation still counts.

Blank lines are ignored. Sections not in ``SHARED`` (each file's introduction, the 1.x section, the page's
Related list) may differ. On drift it prints a unified diff per section and exits 1; otherwise it prints
nothing and exits 0.
"""

from __future__ import annotations

import difflib
import re
import sys
from pathlib import Path
from typing import TextIO

UPGRADE = "UPGRADE.md"
PAGE = "docs/project/upgrading.md"

# The ``## `` sections the page copies from UPGRADE.md. A new release's section goes here when it is copied.
SHARED = (
    "## 2.0.0a1",
    "## Upgrading between 2.0 development releases: personal MCP tokens",
)

_FENCE = re.compile(r"^(```|~~~)")
_LIST_ITEM = re.compile(r"^(?:[-*+]|\d+[.)]) +")


def _sections(text: str) -> dict[str, list[str]]:
    """Each ``## `` heading to its lines, up to the next ``## `` heading (outside code blocks)."""
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    fenced = False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and line.startswith("## "):
            current = sections.setdefault(line.rstrip(), [])
            continue
        if current is not None:
            current.append(line)
    return sections


def _upgrade_links(line: str) -> str:
    """Rewrite UPGRADE.md's repository-root links as the page's, relative to docs/project/."""
    return line.replace("](docs/project/", "](").replace("](docs/", "](../")


def _normalised(lines: list[str]) -> list[str]:
    """The lines with list-nested indentation taken off and blank lines dropped.

    In a list item, every line loses its leading spaces, except in a code block nested in the item: there
    each line loses only the fence's own indentation, so indentation inside the code still counts. Code
    blocks at the top level are left alone, and so is everything inside them.
    """
    out: list[str] = []
    in_item = False
    top_fence = False
    nested_fence: int | None = None  # the fence's indentation, inside a code block nested in a list item
    for raw in lines:
        line = raw.rstrip()
        if not line:
            continue
        indent = len(line) - len(line.lstrip(" "))
        if top_fence:
            top_fence = not _FENCE.match(line)
            out.append(line)
        elif indent == 0:
            in_item = bool(_LIST_ITEM.match(line))
            top_fence = not in_item and bool(_FENCE.match(line))
            nested_fence = None
            out.append(line)
        elif not in_item:
            out.append(line)
        elif nested_fence is not None:
            out.append(line[min(nested_fence, indent) :])
            if _FENCE.match(line.lstrip(" ")):
                nested_fence = None
        else:
            if _FENCE.match(line.lstrip(" ")):
                nested_fence = indent
            out.append(line.lstrip(" "))
    return out


def compare(upgrade: str, page: str) -> list[str]:
    """One problem per shared section that differs (a unified diff), or is missing from either file."""
    upgrade_sections = _sections(upgrade)
    page_sections = _sections(page)
    problems: list[str] = []
    for heading in SHARED:
        files = ((UPGRADE, upgrade_sections), (PAGE, page_sections))
        missing = [name for name, sections in files if heading not in sections]
        if missing:
            problems.append(f"{heading!r} is missing from {' and '.join(missing)}")
            continue
        expected = _normalised([_upgrade_links(line) for line in upgrade_sections[heading]])
        actual = _normalised(page_sections[heading])
        if expected != actual:
            diff = difflib.unified_diff(expected, actual, f"{UPGRADE} (normalised)", PAGE, lineterm="", n=1)
            problems.append(f"{heading} differs:\n" + "\n".join(diff))
    return problems


def main(root: Path, out: TextIO) -> int:
    upgrade = (root / UPGRADE).read_text(encoding="utf-8")
    page = (root / PAGE).read_text(encoding="utf-8")
    problems = compare(upgrade, page)
    if not problems:
        return 0
    out.write(f"{PAGE} no longer matches {UPGRADE}. Copy the change across (see scripts/check_upgrade_copy.py):\n\n")
    out.write("\n\n".join(problems) + "\n")
    return 1


if __name__ == "__main__":
    sys.exit(main(Path(__file__).resolve().parents[1], sys.stdout))
