"""The template engine: escaping always on, `safe` gone, `{% autoescape false %}` refused, `trusted_html` the one way."""

from pathlib import Path

import pytest
from jinja2 import TemplateSyntaxError
from markupsafe import Markup

from bast.views.engine import Templates, autoescaped, trusted_html

XSS = '<script>alert("x")</script>'


def _templates(tmp_path: Path, **files: str) -> Templates:
    for name, body in files.items():
        path = tmp_path / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    return Templates(tmp_path, debug=False)


async def test_values_are_escaped(tmp_path: Path) -> None:
    templates = _templates(tmp_path, **{"page.html": "<p>{{ name }}</p>"})
    body = await templates.render("page.html", {"name": XSS})
    assert "<script>" not in body
    assert "&lt;script&gt;" in body


async def test_attribute_values_are_escaped(tmp_path: Path) -> None:
    templates = _templates(tmp_path, **{"page.html": '<a title="{{ name }}">x</a>'})
    body = await templates.render("page.html", {"name": '" onmouseover="alert(1)'})
    assert '" onmouseover' not in body
    assert "&#34; onmouseover" in body


async def test_any_file_suffix_but_txt_is_escaped(tmp_path: Path) -> None:
    templates = _templates(tmp_path, **{"page.xml": "{{ name }}", "page": "{{ name }}", "page.htm": "{{ name }}"})
    for name in ("page.xml", "page", "page.htm"):
        assert "<script>" not in await templates.render(name, {"name": XSS})


async def test_txt_templates_are_plain_text(tmp_path: Path) -> None:
    templates = _templates(tmp_path, **{"mail.txt": "Hello {{ name }}"})
    assert await templates.render("mail.txt", {"name": "Ada & Co <ada@x.io>"}) == "Hello Ada & Co <ada@x.io>"
    assert not autoescaped("mail.txt")
    assert autoescaped("mail.html")


async def test_the_safe_filter_is_gone(tmp_path: Path) -> None:
    templates = _templates(tmp_path, **{"page.html": "{{ name|safe }}"})
    with pytest.raises(TemplateSyntaxError, match="safe"):
        await templates.render("page.html", {"name": XSS})


@pytest.mark.parametrize("option", ["false", "False", "0", "none", "flag", "not true"])
async def test_autoescape_cannot_be_turned_off_for_a_block(tmp_path: Path, option: str) -> None:
    templates = _templates(tmp_path, **{"page.html": f"{{% autoescape {option} %}}{{{{ name }}}}{{% endautoescape %}}"})
    with pytest.raises(TemplateSyntaxError, match="cannot be turned off"):
        await templates.render("page.html", {"name": XSS, "flag": False})


async def test_autoescape_true_is_allowed(tmp_path: Path) -> None:
    templates = _templates(tmp_path, **{"page.html": "{% autoescape true %}{{ name }}{% endautoescape %}"})
    assert "&lt;script&gt;" in await templates.render("page.html", {"name": XSS})


async def test_autoescape_false_in_an_included_template_is_refused(tmp_path: Path) -> None:
    templates = _templates(
        tmp_path,
        **{
            "page.html": "{% include 'part.html' %}",
            "part.html": "{% autoescape false %}{{ name }}{% endautoescape %}",
        },
    )
    with pytest.raises(TemplateSyntaxError):
        await templates.render("page.html", {"name": XSS})


async def test_trusted_html_is_the_one_way_to_show_raw_html(tmp_path: Path) -> None:
    templates = _templates(tmp_path, **{"page.html": "{{ a|trusted_html }}|{{ b }}|{{ c }}"})
    body = await templates.render("page.html", {"a": "<b>a</b>", "b": trusted_html("<i>b</i>"), "c": "<u>c</u>"})
    assert body == "<b>a</b>|<i>b</i>|&lt;u&gt;c&lt;/u&gt;"
    assert isinstance(trusted_html("x"), Markup)
    marked = Markup("<b>x</b>")
    assert trusted_html(marked) is marked


async def test_app_templates_override_built_ins(tmp_path: Path) -> None:
    templates = _templates(tmp_path, **{"bast__error.html": "mine {{ status }}"})
    assert await templates.render("bast/error.html", {"status": 404}) == "mine 404"


async def test_built_in_templates_are_found_without_an_app_directory() -> None:
    templates = Templates(None, debug=False)
    assert templates.exists("bast/sign_in.html")
    assert not templates.exists("nope.html")


async def test_templates_cannot_escape_their_directory(tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_text("secret")
    inner = tmp_path / "templates"
    inner.mkdir()
    templates = Templates(inner, debug=False)
    assert not templates.exists("../secret.txt")


async def test_globals_reach_every_template(tmp_path: Path) -> None:
    templates = _templates(tmp_path, **{"page.html": "{{ static('a.css') }}"})
    templates.add_global("static", lambda path: f"/static/{path}")  # pyright: ignore[reportUnknownLambdaType]
    assert await templates.render("page.html", {}) == "/static/a.css"


async def test_an_undefined_variable_fails_loudly(tmp_path: Path) -> None:
    from jinja2 import UndefinedError

    templates = _templates(tmp_path, **{"page.html": "<p>{{ nmae }}</p>", "field.html": "{{ order.totl }}"})
    with pytest.raises(UndefinedError, match="nmae"):
        await templates.render("page.html", {"name": "x"})
    with pytest.raises(UndefinedError, match="totl"):
        await templates.render("field.html", {"order": {"total": 1}})


async def test_is_defined_still_asks(tmp_path: Path) -> None:
    templates = _templates(tmp_path, **{"page.html": "{% if name is defined %}{{ name }}{% else %}none{% endif %}"})
    assert await templates.render("page.html", {}) == "none"


def test_check_finds_every_template_that_does_not_compile(tmp_path: Path) -> None:
    templates = _templates(
        tmp_path,
        **{
            "ok.html": "{{ name|upper }}",
            "syntax.html": "{% if %}",
            "filter.html": "{{ name|no_such_filter }}",
            "test.html": "{% if name is no_such_test %}x{% endif %}",
            "safe.html": "{{ name|safe }}",
            "off.html": "{% autoescape false %}x{% endautoescape %}",
            "sub__unclosed.html": "{% for x in y %}",
        },
    )
    problems = templates.check()
    assert [problem.name for problem in problems] == [
        "filter.html",
        "off.html",
        "safe.html",
        "sub/unclosed.html",
        "syntax.html",
        "test.html",
    ]
    assert all(problem.line is not None for problem in problems)
    assert "no_such_filter" in str(problems[0])


def test_the_built_in_templates_compile() -> None:
    assert Templates(None, debug=False).check() == []


def test_check_skips_hidden_files_and_lists_every_unknown_name(tmp_path: Path) -> None:
    templates = _templates(
        tmp_path,
        **{
            "page.html": "{{ a|nope_one }}\n{% if b is nope_two %}{% endif %}\n{{ c|nope_three }}",
            "ok.html": "fine",
        },
    )
    (tmp_path / ".DS_Store").write_bytes(b"\x00\x87\xff binary")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_bytes(b"\xff\xfe")
    problems = templates.check()
    assert [(problem.name, problem.line) for problem in problems] == [("page.html", 1), ("page.html", 2), ("page.html", 3)]
    assert ["nope_one" in str(problems[0]), "nope_two" in str(problems[1]), "nope_three" in str(problems[2])] == [True] * 3


@pytest.mark.parametrize(
    "page",
    [
        '<p>{% include "part.txt" %}</p>',
        '{% extends "part.txt" %}',
        '{% import "part.txt" as part %}',
        '{% from "part.txt" import x %}',
    ],
)
async def test_an_html_template_cannot_pull_in_a_text_one(tmp_path: Path, page: str) -> None:
    templates = _templates(tmp_path, **{"page.html": page, "part.txt": "Hello {{ name }}"})
    with pytest.raises(TemplateSyntaxError, match="plain-text template"):
        await templates.render("page.html", {"name": XSS})
    assert [problem.name for problem in templates.check()] == ["page.html"]


async def test_a_computed_text_include_is_refused_at_render(tmp_path: Path) -> None:
    from jinja2 import TemplateRuntimeError

    templates = _templates(tmp_path, **{"page.html": "{% include which %}", "part.txt": "Hello {{ name }}"})
    with pytest.raises(TemplateRuntimeError, match="plain-text template"):
        await templates.render("page.html", {"name": XSS, "which": "part.txt"})


async def test_text_templates_may_include_text_and_html_may_include_html(tmp_path: Path) -> None:
    templates = _templates(
        tmp_path,
        **{"mail.txt": '{% include "sig.txt" %}', "sig.txt": "-- {{ name }}", "a.html": '{% include "b.html" %}', "b.html": "{{ name }}"},
    )
    assert await templates.render("mail.txt", {"name": "A & B"}) == "-- A & B"
    assert await templates.render("a.html", {"name": "A & B"}) == "A &amp; B"
