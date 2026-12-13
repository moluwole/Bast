"""scripts/check_upgrade_copy.py fails when the docs site's copy of the upgrade guide drifts from UPGRADE.md.

The two files differ on purpose in two ways, which the check normalises away: UPGRADE.md's links are relative
to the repository root and the page's to docs/project/, and the page indents the blocks nested in a list
item by 4 spaces where UPGRADE.md uses the marker's width. Any other difference in a shared section fails.
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_upgrade_copy", ROOT / "scripts" / "check_upgrade_copy.py")
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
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


def test_a_shared_heading_missing_from_either_file_is_reported() -> None:
    problems = _problems(UPGRADE.replace("## 2.0.0a1", "## 2.0.0a2"), PAGE)
    assert any("'## 2.0.0a1'" in problem and "UPGRADE.md" in problem for problem in problems)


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
