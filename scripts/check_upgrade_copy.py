"""Fail when the docs site's copy of the upgrade guide drifts from UPGRADE.md.

docs/project/upgrading.md carries UPGRADE.md's release sections word for word, as a copy: the site cannot
include UPGRADE.md, whose links are relative to the repository root. CI (the ``docs`` job) runs::

    uv run python scripts/check_upgrade_copy.py

Every ``## `` section of UPGRADE.md, apart from those in ``NOT_COPIED``, must be on the page too, in the same
order, and its whole text (down to the next ``## `` heading) must be the same once the two known differences
are normalised away:

- **Links.** UPGRADE.md's ``](docs/project/X)`` is the page's ``](X)``, and ``](docs/X)`` is ``](../X)``.
- **Indentation in lists.** GitHub's Markdown nests a block in a list item (a later paragraph, a code block,
  a nested list) at the item's text, 2 spaces in for ``- ``. The site's Markdown needs 4 spaces per level.
  So each block is compared by how deep it is nested, not by its spaces, and on the page every block in a
  list must sit at exactly 4 spaces per level. Inside a nested code block only the fence's own indentation
  is taken off, so the code's indentation still counts. A wrapped line of a paragraph may be indented any way;
  so may any line straight after paragraph text with no blank line (a table row, a quote), whose text still counts.

A blank line between paragraphs counts (a run of them counts as one); one before a list item or a heading,
or after a code block, does not, since it changes nothing on either site. Sections only the page has (its
version policy, its Related list) are not checked. On drift it prints, per section, a diff of the
normalised text, each change headed by its first line's number in both files, and exits 1; otherwise it
prints nothing and exits 0.
"""

from __future__ import annotations

import difflib
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

UPGRADE = "UPGRADE.md"
PAGE = "docs/project/upgrading.md"

# UPGRADE.md's ``## `` sections the page words its own way, so they are not compared.
NOT_COPIED = ("## Upgrading to 2.0 from 1.x",)

_FENCE = re.compile(r"^(```|~~~)")
_LIST_ITEM = re.compile(r"^(?:[-*+]|\d+[.)]) +")
_INDENT = "    "


@dataclass
class _Normalised:
    lines: list[str] = field(default_factory=list[str])
    numbers: list[int] = field(default_factory=list[int])  # each line's number in its file
    problems: list[str] = field(default_factory=list[str])

    def add(self, line: str, number: int) -> None:
        self.lines.append(line)
        self.numbers.append(number)


def _sections(text: str) -> dict[str, list[tuple[int, str]]]:
    """Each ``## `` heading to its numbered lines, up to the next ``## `` heading (outside code blocks)."""
    sections: dict[str, list[tuple[int, str]]] = {}
    current: list[tuple[int, str]] | None = None
    fenced = False
    for number, line in enumerate(text.splitlines(), start=1):
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and line.startswith("## "):
            current = sections.setdefault(line.rstrip(), [])
            continue
        if current is not None:
            current.append((number, line))
    return sections


def _upgrade_links(line: str) -> str:
    """Rewrite UPGRADE.md's repository-root links as the page's, relative to docs/project/."""
    return line.replace("](docs/project/", "](").replace("](docs/", "](../")


def _normalised(lines: list[tuple[int, str]], *, page: bool) -> _Normalised:
    """Each line re-indented by its nesting depth (4 spaces a level), as described in the module docstring."""
    result = _Normalised()
    content_columns: list[int] = []  # the text column of each open list item, outermost first
    fence: int | None = None  # inside a code block: the fence's indentation
    blank = False  # a blank line came before this one
    after_text = False  # the line before was paragraph text, so this one may be a wrapped line of it
    depth = 0  # the nesting depth of the current block's text
    after_fence = False  # the last non-blank line closed a code block
    for number, raw in lines:
        line = raw.rstrip()
        indent = len(line) - len(line.lstrip(" "))
        text = line.lstrip(" ")
        if fence is not None:
            result.add(_INDENT * depth + line[min(fence, indent) :], number)
            if _FENCE.match(text):
                fence = None
                after_fence = True
            continue
        if not line:
            blank = True
            after_text = False
            continue
        item = _LIST_ITEM.match(text)
        if after_text and not item and not _FENCE.match(text) and not text.startswith("#"):
            result.add(_INDENT * depth + text, number)  # a wrapped line: its indentation does not matter
            continue
        if blank and not item and not text.startswith("#") and not after_fence:
            result.add("", number - 1)
        blank = after_fence = False
        while content_columns and content_columns[-1] > indent:
            content_columns.pop()
        depth = len(content_columns)
        if page and indent != len(_INDENT) * depth:
            result.problems.append(
                f"{PAGE}:{number}: indented {indent} spaces, but the site's Markdown needs {len(_INDENT) * depth}"
                " here (4 a level), or the block leaves its list item"
            )
        result.add(_INDENT * depth + text, number)
        if item:
            content_columns.append(indent + len(item.group(0)))
            depth += 1
        if _FENCE.match(text):
            fence = indent
            after_text = False
        else:
            after_text = True
    return result


def _diff(heading: str, expected: _Normalised, actual: _Normalised) -> str:
    out = [f"{heading} differs (both sides normalised):"]
    matcher = difflib.SequenceMatcher(a=expected.lines, b=actual.lines, autojunk=False)
    for group in matcher.get_grouped_opcodes(1):
        first = next(opcode for opcode in group if opcode[0] != "equal")
        upgrade_at = expected.numbers[first[1]] if first[1] < len(expected.numbers) else "end"
        page_at = actual.numbers[first[3]] if first[3] < len(actual.numbers) else "end"
        out.append(f"@@ {UPGRADE} line {upgrade_at}, {PAGE} line {page_at} @@")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                out.extend(" " + line for line in expected.lines[i1:i2])
                continue
            out.extend("-" + line for line in expected.lines[i1:i2])
            out.extend("+" + line for line in actual.lines[j1:j2])
    return "\n".join(out)


def compare(upgrade: str, page: str) -> list[str]:
    """One problem per copied section that differs, is missing or is out of order, and per badly indented line."""
    upgrade_sections = _sections(upgrade)
    page_sections = _sections(page)
    copied = [heading for heading in upgrade_sections if heading not in NOT_COPIED]
    problems: list[str] = []
    missing = [heading for heading in copied if heading not in page_sections]
    problems.extend(f"{heading!r} is in {UPGRADE} but missing from {PAGE}" for heading in missing)
    on_page = [heading for heading in page_sections if heading in copied]
    if [heading for heading in copied if heading in page_sections] != on_page:
        problems.append(f"{PAGE} has the sections in a different order from {UPGRADE}: {on_page}")
    for heading in copied:
        if heading in missing:
            continue
        expected = _normalised([(n, _upgrade_links(line)) for n, line in upgrade_sections[heading]], page=False)
        actual = _normalised(page_sections[heading], page=True)
        problems.extend(actual.problems)
        if expected.lines != actual.lines:
            problems.append(_diff(heading, expected, actual))
    return problems


def main(root: Path, out: TextIO) -> int:
    upgrade = (root / UPGRADE).read_text(encoding="utf-8")
    page = (root / PAGE).read_text(encoding="utf-8")
    problems = compare(upgrade, page)
    if not problems:
        return 0
    out.write(
        f"{PAGE} no longer matches {UPGRADE}. Copy the change across. The page's links are relative to"
        " docs/project/ (docs/X.md becomes ../X.md), and in a list each nested block is indented 4 spaces a"
        " level; the diff shows both files after those two differences are taken out. See"
        " scripts/check_upgrade_copy.py.\n\n"
    )
    out.write("\n\n".join(problems) + "\n")
    return 1


if __name__ == "__main__":
    sys.exit(main(Path(__file__).resolve().parents[1], sys.stdout))
