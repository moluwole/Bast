"""Mail rendered from the same templates as the pages (`send(template=...)`)."""

from pathlib import Path

import pytest

from bast import Bast, Settings
from bast.errors import ConfigurationError, InvalidInput
from bast.mail import send
from bast.testing import MailFake
from tests.views.support import SECRET, XSS


def _app(features: list[str]) -> Bast:
    return Bast(modules=[], features=features, settings=Settings(app_key=SECRET, mail_mailer="memory"))


def _templates(**files: str) -> None:
    for name, body in files.items():
        path = Path.cwd() / "templates" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)


async def test_template_renders_html_and_text(fresh_process: None) -> None:
    _templates(**{"mail/welcome.html": "<p>Hi {{ name }}</p>", "mail/welcome.txt": "Hi {{ name }}"})
    mail = MailFake.for_app(_app(["mail", "views"]))
    await send("ada@x.io", "Welcome", template="mail/welcome", context={"name": XSS})
    [message] = mail.sent
    assert message.html == "<p>Hi &lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;</p>"
    assert message.text == f"Hi {XSS}"


async def test_text_part_is_optional(fresh_process: None) -> None:
    _templates(**{"mail/note.html": "<p>{{ n }}</p>"})
    mail = MailFake.for_app(_app(["mail", "views"]))
    await send("ada@x.io", "Note", template="mail/note", context={"n": 1})
    [message] = mail.sent
    assert message.html == "<p>1</p>"
    assert message.text is None


async def test_template_needs_the_views_feature(fresh_process: None) -> None:
    _app(["mail"])
    with pytest.raises(ConfigurationError, match="views"):
        await send("ada@x.io", "Welcome", template="mail/welcome")


async def test_template_and_body_together_are_refused(fresh_process: None) -> None:
    _templates(**{"mail/note.html": "x"})
    _app(["mail", "views"])
    with pytest.raises(InvalidInput):
        await send("ada@x.io", "Note", "body", template="mail/note")
    with pytest.raises(InvalidInput):
        await send("ada@x.io", "Note", "body", context={"a": 1})
