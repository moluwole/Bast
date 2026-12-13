"""scripts/check_upgrade_copy.py fails when the docs site's copy of the upgrade guide drifts from UPGRADE.md.

The two files differ on purpose in two ways, which the check normalises away: UPGRADE.md's links are relative
to the repository root and the page's to docs/project/, and the page indents the blocks nested in a list
item by 4 spaces where UPGRADE.md uses the marker's width. Any other difference in a shared section fails.
"""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_upgrade_copy", ROOT / "scripts" / "check_upgrade_copy.py")
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
sys.modules["check_upgrade_copy"] = check  # dataclasses look their module up there
_spec.loader.exec_module(check)

UPGRADE = """\
# Upgrade guide

Root-only introduction, with a [link](docs/project/stability.md).

## 2.0.0a1

Intro to the release.

### A change

**Likelihood of impact: low.** See [the guide](docs/deploying.md#migrations) and
[stability](docs/project/stability.md), or [GitHub](https://github.com/moluwole/Bast).

- **A list item** whose first paragraph
  wraps onto a second line.

  ```python
  def upgrade() -> None:
      pass
  ```

  A later paragraph of the same item.
- A second item, with a nested list:
  - a nested item
    that wraps.

```sh
panther migration:run
```

### Another change

1. A numbered item
   that wraps.

   A later paragraph.

## Upgrading to 2.0 from 1.x

Different on purpose.

## Upgrading between 2.0 development releases: personal MCP tokens

Shared text, see [tokens](docs/features/mcp-tokens.md).
"""

PAGE = """\
# Upgrading from 1.x

The page's own introduction.

## The version policy

Only on the page.

## 2.0.0a1

Intro to the release.

### A change

**Likelihood of impact: low.** See [the guide](../deploying.md#migrations) and
[stability](stability.md), or [GitHub](https://github.com/moluwole/Bast).

- **A list item** whose first paragraph
  wraps onto a second line.

    ```python
    def upgrade() -> None:
        pass
    ```

    A later paragraph of the same item.

- A second item, with a nested list:
    - a nested item
      that wraps.

```sh
panther migration:run
```

### Another change

1. A numbered item
   that wraps.

    A later paragraph.

## Upgrading to 2.0 from 1.x

Not the same text at all.

## Upgrading between 2.0 development releases: personal MCP tokens

Shared text, see [tokens](../features/mcp-tokens.md).

## Related

- Only on the page.
"""


def _problems(upgrade: str, page: str) -> list[str]:
    return check.compare(upgrade, page)


def test_copies_that_differ_only_in_links_and_indentation_match() -> None:
    assert _problems(UPGRADE, PAGE) == []


def test_a_changed_word_in_a_shared_section_is_reported() -> None:
    problems = _problems(UPGRADE, PAGE.replace("Likelihood of impact: low.", "Likelihood of impact: high."))
    assert len(problems) == 1
    assert "## 2.0.0a1" in problems[0]
    assert "Likelihood of impact: high." in problems[0]


def test_a_change_in_the_mcp_tokens_section_is_reported() -> None:
    problems = _problems(UPGRADE, PAGE.replace("Shared text, see", "Other text, see"))
    assert len(problems) == 1
    assert "personal MCP tokens" in problems[0]


def test_a_link_to_a_different_page_is_reported() -> None:
    assert _problems(UPGRADE, PAGE.replace("](../deploying.md#migrations)", "](../deploying.md#rollback)")) != []


def test_a_section_missing_from_the_page_is_reported() -> None:
    page = PAGE.replace("### Another change\n\n1. A numbered item\n   that wraps.\n\n    A later paragraph.\n\n", "")
    problems = _problems(UPGRADE, page)
    assert problems != []
    assert "### Another change" in problems[0]


def test_a_new_section_in_upgrade_md_must_be_copied_to_the_page() -> None:
    upgrade = UPGRADE.replace("## 2.0.0a1", "## 2.0.0a2\n\nThe next release.\n\n## 2.0.0a1")
    problems = _problems(upgrade, PAGE)
    assert problems == ["'## 2.0.0a2' is in UPGRADE.md but missing from docs/project/upgrading.md"]


def test_a_section_renamed_on_one_side_is_reported() -> None:
    problems = _problems(UPGRADE.replace("## 2.0.0a1", "## 2.0.0a2"), PAGE)
    assert any("'## 2.0.0a2'" in problem for problem in problems)


def test_sections_in_a_different_order_are_reported() -> None:
    tokens = "## Upgrading between 2.0 development releases: personal MCP tokens"
    tokens_section = PAGE[PAGE.index(tokens) : PAGE.index("## Related")]
    page = PAGE.replace(tokens_section, "").replace("## 2.0.0a1", tokens_section + "## 2.0.0a1")
    assert any("different order" in problem for problem in _problems(UPGRADE, page))


def test_a_nested_block_indented_2_spaces_on_the_page_is_reported() -> None:
    page = PAGE.replace("    A later paragraph of the same item.", "  A later paragraph of the same item.")
    problems = _problems(UPGRADE, page)
    assert len(problems) == 1
    assert "indented 2 spaces, but the site's Markdown needs 4" in problems[0]


def test_a_nested_item_moved_out_of_its_list_is_reported() -> None:
    page = PAGE.replace("    - a nested item\n      that wraps.", "- a nested item\n  that wraps.")
    assert _problems(UPGRADE, page) != []


def test_a_removed_paragraph_break_is_reported() -> None:
    page = PAGE.replace("Intro to the release.\n\n### A change", "Intro to the release.\n### A change")
    assert _problems(UPGRADE, page) == []  # a heading is its own block, blank line or not
    page = PAGE.replace("    ```\n\n    A later paragraph", "    ```\n    A later paragraph")
    assert _problems(UPGRADE, page) == []  # a code block ends at its fence
    page = PAGE.replace(
        "[stability](stability.md), or [GitHub](https://github.com/moluwole/Bast).\n\n- **A list item**",
        "[stability](stability.md), or [GitHub](https://github.com/moluwole/Bast).\n- **A list item**",
    )
    assert _problems(UPGRADE, page) == []  # the blank line before a list item is not compared
    upgrade = UPGRADE.replace("Shared text, see", "First paragraph.\n\nShared text, see")
    page = PAGE.replace("Shared text, see", "First paragraph.\nShared text, see")
    assert _problems(upgrade, page) != []


def test_the_diff_names_the_line_in_both_files() -> None:
    problems = _problems(UPGRADE, PAGE.replace("A second item,", "A 2nd item,"))
    assert len(problems) == 1
    upgrade_line = UPGRADE.splitlines().index("- A second item, with a nested list:") + 1
    page_line = PAGE.splitlines().index("- A second item, with a nested list:") + 1
    assert f"UPGRADE.md line {upgrade_line}, docs/project/upgrading.md line {page_line}" in problems[0]


def test_indentation_inside_a_top_level_code_block_is_not_normalised() -> None:
    page = PAGE.replace("panther migration:run\n```", "  panther migration:run\n```")
    assert _problems(UPGRADE, page) != []


def test_indentation_inside_a_nested_code_block_still_counts() -> None:
    page = PAGE.replace("    def upgrade() -> None:\n        pass", "    def upgrade() -> None:\n    pass")
    assert _problems(UPGRADE, page) != []


def test_sections_outside_the_shared_ones_may_differ() -> None:
    page = PAGE.replace("Only on the page.", "Anything at all.").replace("Not the same text", "Other text")
    assert _problems(UPGRADE, page) == []


def test_main_exits_0_on_the_repository_files_when_they_match(tmp_path: Path) -> None:
    (tmp_path / "docs" / "project").mkdir(parents=True)
    (tmp_path / "UPGRADE.md").write_text(UPGRADE, encoding="utf-8")
    (tmp_path / "docs" / "project" / "upgrading.md").write_text(PAGE, encoding="utf-8")
    out = io.StringIO()
    assert check.main(tmp_path, out) == 0
    assert out.getvalue() == ""


def test_main_exits_1_and_prints_a_diff_on_drift(tmp_path: Path) -> None:
    (tmp_path / "docs" / "project").mkdir(parents=True)
    (tmp_path / "UPGRADE.md").write_text(UPGRADE, encoding="utf-8")
    drifted = PAGE.replace("A second item,", "A 2nd item,")
    (tmp_path / "docs" / "project" / "upgrading.md").write_text(drifted, encoding="utf-8")
    out = io.StringIO()
    assert check.main(tmp_path, out) == 1
    assert "-- A second item," in out.getvalue()
    assert "+- A 2nd item," in out.getvalue()
