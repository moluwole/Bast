"""Templates for the `views` feature: one Jinja2 environment, wrapped so apps never import Jinja.

The environment reads the app's templates directory (`VIEWS_TEMPLATES_DIR`) first, then Bast's built-in
templates (`bast/sign_in.html`, `bast/error.html`, ...), so an app overrides a built-in by writing a file of the
same name. Rules no setting changes:

- **Autoescape is always on**, for every template but a `*.txt` one (a plain-text mail part, rendered as
  `text/plain`, never as HTML).
- **`{% autoescape false %}` is refused** when the template compiles (`TemplateSyntaxError`): escaping cannot be
  turned off for a block either. `{% autoescape true %}` is allowed.
- **Jinja's `safe` filter is removed.** Marking a value safe is explicit and searchable: `|trusted_html` in a
  template, `trusted_html(value)` in Python. A `markupsafe.Markup` built by hand passes through too: it is the same
  promise under another name, and the docs say so.
- **Undefined is an error** (Jinja's `StrictUndefined`): a misspelled variable or a missing field raises when
  the template renders instead of printing nothing. `{% if name is defined %}` still asks. The error page never
  shows the template source (see `bast.views.pages`).
- Templates come from files only (no rendering from a string).

Python's type checker cannot see inside a template, so `Templates.check()` compiles every template (syntax,
unknown filters and tests, the escaping rules) without rendering it: `panther views:check` and
`bast.testing.check_templates()` run it, so a broken template fails CI rather than a request.

In `DEBUG` a changed template is reloaded; otherwise each is compiled once.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, override

from jinja2 import (
    ChoiceLoader,
    Environment,
    FileSystemLoader,
    PackageLoader,
    StrictUndefined,
    TemplateNotFound,
    TemplateRuntimeError,
    TemplateSyntaxError,
    nodes,
)
from jinja2.loaders import BaseLoader
from markupsafe import Markup

TRUSTED_FILTER: Final = "trusted_html"
"""The template filter that marks a value as safe HTML (`|trusted_html`)."""

TEXT_SUFFIX: Final = ".txt"
"""Templates named with this suffix are plain text: not escaped, and served as `text/plain`."""


def trusted_html(value: object) -> Markup:
    """`value` marked as HTML that is safe to show as it is: it will not be escaped.

    This is the one way to switch escaping off for a value (`|trusted_html` in a template is the same). Use it only
    for HTML your own code built from trusted parts; never for anything a user typed. Search for `trusted_html` to
    find every place a template shows unescaped HTML."""
    if isinstance(value, Markup):
        return value
    return Markup(str(value))


def autoescaped(name: str | None) -> bool:
    """Whether the template `name` is escaped: every one but a `*.txt` one."""
    return name is None or not name.endswith(TEXT_SUFFIX)


_TEXT_IN_HTML: Final = (
    "{!r} is a plain-text template (not escaped): an HTML template cannot include, extend or import it. "
    "Move what both share into an .html template."
)


class _Environment(Environment):
    """Jinja's environment, refusing `{% autoescape false %}` (and any `autoescape` that is not the constant
    `true`) in every template it compiles."""

    @override
    def _parse(self, source: str, name: str | None, filename: str | None) -> nodes.Template:
        tree = super()._parse(source, name, filename)
        for node in tree.find_all(nodes.EvalContextModifier):
            for option in node.options:
                if option.key == "autoescape" and not (
                    isinstance(option.value, nodes.Const) and option.value.value is True
                ):
                    raise TemplateSyntaxError(
                        "Escaping cannot be turned off in a Bast template: mark one value with |trusted_html instead",
                        node.lineno,
                        name,
                        filename,
                    )
        if autoescaped(name):
            for node in tree.find_all((nodes.Include, nodes.Extends, nodes.Import, nodes.FromImport)):
                target = node.template
                if isinstance(target, nodes.Const) and isinstance(target.value, str) and not autoescaped(target.value):
                    raise TemplateSyntaxError(_TEXT_IN_HTML.format(target.value), node.lineno, name, filename)
        return tree

    @override
    def join_path(self, template: str, parent: str) -> str:
        # Every include, extends and import passes here with its parent, a name computed at render time included.
        if autoescaped(parent) and not autoescaped(template):
            raise TemplateRuntimeError(_TEXT_IN_HTML.format(template))
        return template


@dataclass(frozen=True)
class TemplateProblem:
    """A template that does not compile (`Templates.check`)."""

    name: str
    line: int | None
    message: str

    def __str__(self) -> str:
        where = self.name if self.line is None else f"{self.name}:{self.line}"
        return f"{where}: {self.message}"


class Templates:
    """The app's template environment (built once by the `views` feature)."""

    def __init__(self, directory: Path | None, *, debug: bool, globals: Mapping[str, Any] | None = None) -> None:
        loaders: list[BaseLoader] = []
        if directory is not None:
            loaders.append(FileSystemLoader(directory))
        loaders.append(PackageLoader("bast.views", "templates"))
        env = _Environment(
            loader=ChoiceLoader(loaders),
            autoescape=autoescaped,
            enable_async=True,
            auto_reload=debug,
            keep_trailing_newline=True,
            undefined=StrictUndefined,
        )
        del env.filters["safe"]
        env.filters[TRUSTED_FILTER] = trusted_html
        env.globals.update(globals or {})
        self._env = env
        self._directory = directory

    def exists(self, name: str) -> bool:
        """Whether a template called `name` exists (one that exists but does not compile raises)."""
        try:
            self._env.get_template(name)
        except TemplateNotFound:
            return False
        return True

    async def render(self, name: str, context: Mapping[str, Any]) -> str:
        """The template `name` rendered with `context`."""
        template = self._env.get_template(name)
        return await template.render_async(dict(context))

    def check(self) -> "list[TemplateProblem]":
        """Compile every template of the app's directory and Bast's own, without rendering any: the problems
        found, in name and line order. A template's first syntax error (Jinja stops there, as does an attempt to
        turn escaping off) or every unknown filter and test in it. Hidden files (`.DS_Store`, `.git/...`) are not
        templates and are skipped. Nothing is cached that a later render would not compile the same way."""
        problems: list[TemplateProblem] = []
        env = self._env
        assert env.loader is not None
        for name in sorted(env.list_templates()):
            if any(part.startswith(".") for part in name.split("/")):
                continue
            try:
                source, filename, _ = env.loader.get_source(env, name)
                tree = env.parse(source, name, filename)
            except TemplateSyntaxError as exc:
                problems.append(TemplateProblem(exc.name or name, exc.lineno, exc.message or str(exc)))
                continue
            except UnicodeDecodeError:
                problems.append(TemplateProblem(name, None, "not UTF-8 text"))
                continue
            # Jinja reports only the first unknown filter at compile time and defers one inside an `{% if %}` to
            # render time: list every one from the parsed tree.
            unknown = [
                TemplateProblem(name, node.lineno, f"No {kind} named {node.name!r}.")
                for node in tree.find_all((nodes.Filter, nodes.Test))
                for kind, known in [("filter", env.filters) if isinstance(node, nodes.Filter) else ("test", env.tests)]
                if node.name not in known
            ]
            if unknown:
                problems.extend(sorted(unknown, key=lambda problem: problem.line or 0))
                continue
            try:
                env.get_template(name)
            except TemplateSyntaxError as exc:
                problems.append(TemplateProblem(exc.name or name, exc.lineno, exc.message or str(exc)))
        return problems

    def add_global(self, name: str, value: Callable[..., Any] | object) -> None:
        """Make `value` available to every template as `name`."""
        self._env.globals[name] = value  # pyright: ignore[reportArgumentType]  # Jinja's globals take any value
