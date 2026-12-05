"""docs/cli/commands.md documents every `panther` command and every one of its options.

Each command registered on `bast.cli.main` needs a `## `<name>`` section, and the section must
mention each option's long flag (`--allow-drop-tables`), so adding a command or an option without
documenting it fails here.
"""

import re
from pathlib import Path

import click

from bast.cli import main

COMMANDS_PAGE = Path(__file__).resolve().parents[2] / "docs" / "cli" / "commands.md"
HEADING = re.compile(r"^## `([^`]+)`\s*$", re.MULTILINE)


def _sections() -> dict[str, str]:
    """The page's `## `name`` sections: command name to the text up to the next `##` heading."""
    text = COMMANDS_PAGE.read_text(encoding="utf-8")
    matches = list(HEADING.finditer(text))
    sections: dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        following = re.search(r"^## ", text[match.end() : end], re.MULTILINE)
        stop = match.end() + following.start() if following else end
        sections[match.group(1)] = text[match.end() : stop]
    return sections


def _long_flags(command: click.Command) -> list[str]:
    flags: list[str] = []
    for parameter in command.params:
        if not isinstance(parameter, click.Option):
            continue
        flags.extend(name for name in [*parameter.opts, *parameter.secondary_opts] if name.startswith("--"))
    return [flag for flag in flags if flag != "--help"]


def test_every_command_has_a_section() -> None:
    sections = _sections()
    missing = sorted(name for name in main.commands if name not in sections)
    assert missing == [], f"docs/cli/commands.md has no '## `name`' section for: {missing}"


def test_no_section_for_a_command_that_does_not_exist() -> None:
    unknown = sorted(name for name in _sections() if name not in main.commands)
    assert unknown == [], f"docs/cli/commands.md documents commands Panther does not have: {unknown}"


def test_every_option_is_in_its_commands_section() -> None:
    sections = _sections()
    missing: list[str] = []
    for name, command in main.commands.items():
        text = sections.get(name, "")
        missing.extend(f"{name}: {flag}" for flag in _long_flags(command) if flag not in text)
    assert missing == [], f"docs/cli/commands.md does not mention these options: {missing}"


def test_the_global_app_option_is_documented() -> None:
    text = COMMANDS_PAGE.read_text(encoding="utf-8")
    for flag in _long_flags(main):
        assert flag in text
