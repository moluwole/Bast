"""Named mailers: built from settings or config/mail.py at startup, the startup errors, failover wiring,
the `config/mail.py` loader, and the event-loop lifecycle of the HTTP transports."""

import asyncio
import importlib.metadata
import json
import os
import sys
import threading
from collections.abc import Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from bast import hooks
from bast.app import Bast
from bast.config import load_mail_config
from bast.errors import ConfigurationError
from bast.mail.mailers import Mailer, Mailers, build_mailers
from bast.mail.message import Message
from bast.mail.sending import flush_on_shutdown
from bast.mail.transport import PermanentMailError, RetryableMailError, Transport
from bast.mail.transports.console import ConsoleTransport
from bast.mail.transports.failover import FailoverTransport
from bast.mail.transports.memory import MemoryTransport
from bast.mail.transports.resend import ResendTransport
from bast.settings import Settings

FROM = "shop@example.com"
MESSAGE = Message(to=("a@example.com",), subject="Hi", text="Body")


def build(config: dict[str, dict[str, Any]] | None = None, **settings: Any) -> Mailers:
    return build_mailers(Settings(**settings), config)


# --- from settings ---------------------------------------------------------------------------------


def test_default_from_settings_console() -> None:
    mailers = build()
    mailer = mailers.get()
    assert mailer.name == "console"
    assert isinstance(mailer.transport, ConsoleTransport)
    assert mailer.sender is None


def test_settings_mode_builds_only_the_named_mailer(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[str] = []
    real = ConsoleTransport

    def spy(config: Mapping[str, Any]) -> Transport:
        built.append("memory")
        return MemoryTransport()

    monkeypatch.setattr("bast.mail.transport._built_in", lambda: {"console": lambda c: real(), "memory": spy})
    build(mail_mailer="console")
    assert built == []


def test_mail_mailer_selects_named_mailer() -> None:
    mailers = build(mail_mailer="memory", mail_from_address="shop@example.com")
    assert mailers.get().name == "memory"
    assert isinstance(mailers.get().transport, MemoryTransport)
    assert mailers.get().sender == "shop@example.com"
    assert mailers.get("memory") is mailers.get()


def test_smtp_from_settings() -> None:
    mailers = build(
        mail_mailer="smtp",
        mail_host="smtp.example.com",
        mail_port=2525,
        mail_username="u",
        mail_password=SecretStr("pw"),
        mail_from_address="noreply@example.com",
    )
    transport = mailers.get().transport
    assert (transport.host, transport.port, transport.username, transport.password) == (  # type: ignore[attr-defined]
        "smtp.example.com", 2525, "u", "pw",
    )
    assert mailers.get().sender == "noreply@example.com"


def test_provider_settings_reach_the_transport_unwrapped() -> None:
    mailers = build(mail_mailer="resend", resend_key=SecretStr("re_abc"), mail_from_address=FROM)
    assert isinstance(mailers.get().transport, ResendTransport)
    assert mailers.get().transport._key == "re_abc"  # type: ignore[attr-defined]
    mailgun = build(mail_mailer="mailgun", mailgun_domain="mg.example.com", mailgun_secret=SecretStr("k"), mail_from_address=FROM)
    assert mailgun.get().transport.endpoint == "https://api.mailgun.net"  # type: ignore[attr-defined]
    ses = build(mail_mailer="ses", ses_key="AK", ses_secret=SecretStr("S"), ses_region="eu-west-1", mail_from_address=FROM)
    assert ses.get().transport.region == "eu-west-1"  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("settings", "needs"),
    [
        ({"mail_mailer": "resend"}, "RESEND_KEY"),
        ({"mail_mailer": "smtp"}, "MAIL_HOST"),
        ({"mail_mailer": "mailgun", "mailgun_domain": "d"}, "MAILGUN_SECRET"),
        ({"mail_mailer": "mailgun", "mailgun_secret": SecretStr("s")}, "MAILGUN_DOMAIN"),
        ({"mail_mailer": "ses", "ses_key": "k", "ses_secret": SecretStr("s")}, "SES_REGION"),
        ({"mail_mailer": "ses", "ses_region": "r", "ses_secret": SecretStr("s")}, "SES_KEY"),
    ],
)
def test_missing_credentials_named_at_startup(settings: dict[str, Any], needs: str) -> None:
    mailer = settings["mail_mailer"]
    with pytest.raises(ConfigurationError, match=needs) as info:
        build(**settings)
    assert f"MAIL_MAILER={mailer}" in str(info.value)


def test_missing_extra_named_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "httpx", None)
    with pytest.raises(ConfigurationError, match=r"bast\[resend\]"):
        build(mail_mailer="resend", resend_key=SecretStr("re_abc"), mail_from_address=FROM)


def test_unknown_default_named() -> None:
    with pytest.raises(ConfigurationError, match="MAIL_MAILER=sendgrid"):
        build(mail_mailer="sendgrid")
    with pytest.raises(ConfigurationError, match=r"MAIL_MAILER=sendgrid.*config/mail\.py.*main"):
        build({"main": {"transport": "console"}}, mail_mailer="sendgrid")


def test_unknown_mailer_requested_by_name() -> None:
    mailers = build()
    with pytest.raises(ConfigurationError, match="'nope'"):
        mailers.get("nope")


# --- from config/mail.py ---------------------------------------------------------------------------


def test_config_mailers_built_at_startup() -> None:
    mailers = build(
        {
            "main": {"transport": "memory", "from": "Shop <shop@example.com>"},
            "news": {"transport": "console"},
        },
        mail_mailer="main",
    )
    assert mailers.get().name == "main" and mailers.get().sender == "Shop <shop@example.com>"
    assert isinstance(mailers.get("news").transport, ConsoleTransport)
    assert mailers.get("news").sender is None


def test_transport_options_exclude_transport_and_from_and_unwrap_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Mapping[str, Any]] = []

    def factory(config: Mapping[str, Any]) -> Transport:
        seen.append(dict(config))
        return MemoryTransport()

    monkeypatch.setattr("bast.mail.transport._registered", {"custom": factory})
    build({"x": {"transport": "custom", "from": "a@b.co", "token": "t", "retries": 3}}, mail_mailer="x")
    assert seen == [{"token": "t", "retries": 3}]


def test_unknown_transport_named_at_startup() -> None:
    with pytest.raises(ConfigurationError, match=r"'news'.*'postmark'"):
        build({"main": {"transport": "console"}, "news": {"transport": "postmark"}}, mail_mailer="main")


def test_transport_option_error_names_the_mailer() -> None:
    with pytest.raises(ConfigurationError, match=r"'billing'.*'key'"):
        build({"billing": {"transport": "resend", "from": FROM}}, mail_mailer="billing")


@pytest.mark.parametrize(
    "config",
    [
        {"main": "console"},
        {"main": {"from": "a@b.co"}},
        {"main": {"transport": 3}},
    ],
)
def test_malformed_mailer_entry_is_named(config: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError, match="'main'"):
        build(config, mail_mailer="main")


def test_entry_point_transport_configured_like_builtin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Mapping[str, Any]] = []

    def factory(config: Mapping[str, Any]) -> Transport:
        seen.append(dict(config))
        return MemoryTransport()

    class FakeEntryPoint:
        name = "postmark"

        def load(self) -> Any:
            return factory

    monkeypatch.setattr(importlib.metadata, "entry_points", lambda **_: [FakeEntryPoint()])
    mailers = build({"pm": {"transport": "postmark", "token": "abc", "from": "x@y.zz"}}, mail_mailer="pm")
    assert seen == [{"token": "abc"}]
    assert isinstance(mailers.get().transport, MemoryTransport)
    assert mailers.get().sender == "x@y.zz"


def test_secret_values_in_config_reach_the_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    mailers = build({"r": {"transport": "resend", "key": SecretStr("re_x"), "from": FROM}}, mail_mailer="r")
    assert mailers.get().transport._key == "re_x"  # type: ignore[attr-defined]


# --- failover wiring -------------------------------------------------------------------------------


def failover(*names: str, **extra: Any) -> dict[str, Any]:
    return {"transport": "failover", "mailers": list(names), **extra}


async def test_failover_configured_by_mailer_name() -> None:
    mailers = build(
        {
            "primary": {"transport": "memory", "from": "p@example.com"},
            "backup": {"transport": "memory", "from": "b@example.com"},
            "main": failover("primary", "backup", **{"from": "p@example.com"}),
        },
        mail_mailer="main",
    )
    main = mailers.get()
    assert isinstance(main.transport, FailoverTransport)
    assert main.sender == "p@example.com"
    assert [name for name, _ in main.transport.transports] == ["primary", "backup"]
    primary = mailers.get("primary").transport
    assert isinstance(primary, MemoryTransport)
    primary.fail_with = RetryableMailError("down")
    await main.transport.send(MESSAGE, sender="x@example.com")
    backup = mailers.get("backup").transport
    assert isinstance(backup, MemoryTransport) and len(backup.sent) == 1


def test_failover_own_from_wins() -> None:
    mailers = build(
        {"a": {"transport": "memory", "from": "a@x.co"}, "main": failover("a", **{"from": "own@x.co"})},
        mail_mailer="main",
    )
    assert mailers.get().sender == "own@x.co"


def test_failover_can_be_declared_before_its_members() -> None:
    mailers = build({"main": failover("a"), "a": {"transport": "memory"}}, mail_mailer="main", mail_from_address=FROM)
    assert isinstance(mailers.get().transport, FailoverTransport)


def test_failover_of_failover() -> None:
    mailers = build(
        {"a": {"transport": "memory"}, "b": {"transport": "memory"}, "ab": failover("a", "b"), "main": failover("ab", "a")},
        mail_mailer="main",
        mail_from_address=FROM,
    )
    assert isinstance(mailers.get().transport, FailoverTransport)


def test_failover_cycle_rejected() -> None:
    with pytest.raises(ConfigurationError, match=r"'a'.*cycle.*a -> b -> a"):
        build({"a": failover("b"), "b": failover("a")}, mail_mailer="a")


def test_failover_naming_itself_rejected() -> None:
    with pytest.raises(ConfigurationError, match=r"'a'.*itself"):
        build({"a": failover("a")}, mail_mailer="a")


def test_failover_unknown_mailer_rejected() -> None:
    with pytest.raises(ConfigurationError, match=r"'main'.*'ghost'"):
        build({"main": failover("ghost")}, mail_mailer="main")


@pytest.mark.parametrize("mailers", [[], "a", [1], None])
def test_failover_needs_a_list_of_mailer_names(mailers: Any) -> None:
    with pytest.raises(ConfigurationError, match=r"'main'.*mailers"):
        build({"main": {"transport": "failover", "mailers": mailers}, "a": {"transport": "memory"}}, mail_mailer="main")


# --- secrets stay out of everything we print -------------------------------------------------------


def test_repr_and_errors_never_hold_secrets() -> None:
    mailers = build(
        {"r": {"transport": "resend", "key": SecretStr("re_TOPSECRET")}, "s": {"transport": "smtp", "host": "h", "password": "PWSECRET"}},
        mail_mailer="r",
        mail_from_address=FROM,
    )
    text = repr(mailers) + repr(mailers.get()) + repr(mailers.get("s"))
    assert "TOPSECRET" not in text and "PWSECRET" not in text
    assert "'r'" in repr(mailers) and "'s'" in repr(mailers)


def test_missing_credential_message_never_holds_other_secrets() -> None:
    with pytest.raises(ConfigurationError) as info:
        build(mail_mailer="mailgun", mailgun_secret=SecretStr("SUPERSECRET"))
    assert "SUPERSECRET" not in str(info.value)


# --- close ----------------------------------------------------------------------------------------


async def test_close_closes_every_transport_and_survives_a_failure() -> None:
    closed: list[str] = []

    class Closing:
        def __init__(self, name: str, fail: bool = False) -> None:
            self.name, self.fail = name, fail

        async def send(self, message: Message, *, sender: str) -> Any:
            raise AssertionError

        async def close(self) -> None:
            closed.append(self.name)
            if self.fail:
                raise RuntimeError("boom")

    mailers = Mailers(
        {"a": Mailer("a", Closing("a", fail=True), None), "b": Mailer("b", Closing("b"), None)}, default="a"
    )
    await mailers.close()
    assert closed == ["a", "b"]


# --- load_mail_config ------------------------------------------------------------------------------


def _write_mail_config(root: Path, source: str) -> None:
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "__init__.py").write_text("")
    (root / "config" / "mail.py").write_text(source)


def _config_modules() -> dict[str, Any]:
    return {n: m for n, m in sys.modules.items() if n == "config" or n.startswith("config.")}


@pytest.fixture
def fresh_config_modules() -> Iterator[None]:
    """No `config` package imported before the test, and none left behind by it."""
    saved = _config_modules()
    for name in saved:
        del sys.modules[name]
    try:
        yield
    finally:
        for name in _config_modules():
            del sys.modules[name]
        sys.modules.update(saved)


def test_load_mail_config_none_without_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    monkeypatch.chdir(tmp_path)
    assert load_mail_config() is None
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    assert load_mail_config() is None


def test_load_mail_config_reads_mailers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    _write_mail_config(tmp_path, 'mailers = {"main": {"transport": "console", "from": "a@b.co"}}\n')
    monkeypatch.chdir(tmp_path)
    assert load_mail_config() == {"main": {"transport": "console", "from": "a@b.co"}}
    assert str(tmp_path) not in sys.path


@pytest.mark.parametrize("source", ["x = 1\n", "mailers = ['a']\n", "mailers = {'a': 1}\n", "mailers = {1: {}}\n"])
def test_load_mail_config_rejects_bad_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None, source: str
) -> None:
    _write_mail_config(tmp_path, source)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigurationError, match=r"config/mail\.py"):
        load_mail_config()


# --- the module: startup check, hooks, shutdown ----------------------------------------------------


def test_bast_build_raises_the_startup_error(settings: Settings, fresh_process: None) -> None:
    broken = settings.model_copy(update={"mail_mailer": "resend"})
    with pytest.raises(ConfigurationError, match="RESEND_KEY"):
        Bast(features=["mail"], settings=broken)


def test_bast_installs_mailers_and_closes_them_on_shutdown(settings: Settings, fresh_process: None) -> None:
    app = Bast(features=["mail"], settings=settings.model_copy(update={"mail_mailer": "memory"}))
    mailers = hooks.get_hooks().mail
    assert mailers is not None and mailers.get().name == "memory"
    shutdown = hooks.get_hooks().shutdown
    assert mailers.close in shutdown
    # Callbacks run last registered first: mail still being delivered is waited for before the transports close.
    assert shutdown.index(flush_on_shutdown) > shutdown.index(mailers.close)
    assert app.features == {"mail"}


def test_no_mail_feature_no_mailers(settings: Settings, fresh_process: None) -> None:
    Bast(features=[], settings=settings)
    assert hooks.get_hooks().mail is None


def test_bast_reads_config_mail_py_from_the_config_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: Settings, fresh_config_modules: None, fresh_process: None
) -> None:
    _write_mail_config(tmp_path, 'mailers = {"main": {"transport": "memory", "from": "a@b.co"}}\n')
    monkeypatch.chdir(tmp_path)
    Bast(features=["mail"], config_package="config", settings=settings.model_copy(update={"mail_mailer": "main"}))
    mailers = hooks.get_hooks().mail
    assert mailers is not None and mailers.get().sender == "a@b.co"


def test_bast_reads_config_mail_py_from_another_config_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: Settings, fresh_process: None
) -> None:
    package = tmp_path / "shopconf"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "mail.py").write_text('mailers = {"other": {"transport": "memory", "from": "o@b.co"}}\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        Bast(features=["mail"], config_package="shopconf", settings=settings.model_copy(update={"mail_mailer": "other"}))
        mailers = hooks.get_hooks().mail
        assert mailers is not None and mailers.get().sender == "o@b.co"
    finally:
        for name in [n for n in sys.modules if n == "shopconf" or n.startswith("shopconf.")]:
            del sys.modules[name]


def test_features_given_in_code_without_a_config_package_read_no_mail_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: Settings, fresh_config_modules: None, fresh_process: None
) -> None:
    """A `config/mail.py` in the working directory is not imported (it could run anything), and the mailer
    comes from the settings, as the schedule does."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "mail.py").write_text('raise RuntimeError("planted config/mail.py was imported")\n')
    monkeypatch.chdir(tmp_path)
    Bast(features=["mail"], settings=settings.model_copy(update={"mail_mailer": "memory"}))
    mailers = hooks.get_hooks().mail
    assert mailers is not None and mailers.get().name == "memory"
    assert "config.mail" not in sys.modules


# --- event-loop lifecycle ---------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive: the client pools the connection

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.dumps({"id": "msg-1"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return None


@pytest.fixture
def local_resend() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_mailers_survive_being_used_from_two_event_loops(local_resend: str) -> None:
    mailers = build(
        {"main": {"transport": "resend", "key": "re_x", "endpoint": local_resend, "from": "n@example.com"}},
        mail_mailer="main",
    )
    mailer = mailers.get()

    async def send_one() -> str | None:
        return (await mailer.transport.send(MESSAGE, sender="n@example.com")).provider_id

    assert asyncio.run(send_one()) == "msg-1"
    assert asyncio.run(send_one()) == "msg-1"  # a second loop: no "Event loop is closed"
    asyncio.run(mailers.close())  # closing from a third loop is safe too
    assert asyncio.run(send_one()) == "msg-1"  # and a closed transport can be used again (it reopens)
    asyncio.run(mailers.close())


# --- an empty from address is no from address ----------------------------------------------------


def test_empty_mail_from_address_counts_as_unset_in_settings_mode(settings: Settings, fresh_process: None) -> None:
    broken = settings.model_copy(update={"mail_mailer": "smtp", "mail_host": "smtp.example.com", "mail_from_address": ""})
    with pytest.raises(ConfigurationError, match="MAIL_FROM_ADDRESS"):
        Bast(features=["mail"], settings=broken)


def test_empty_mail_from_address_counts_as_unset_in_config_mode() -> None:
    with pytest.raises(ConfigurationError, match=r"'billing'.*'from'.*MAIL_FROM_ADDRESS"):
        build({"billing": {"transport": "smtp", "host": "h"}}, mail_mailer="billing", mail_from_address="")


def test_empty_mailer_from_counts_as_unset() -> None:
    with pytest.raises(ConfigurationError, match=r"'billing'.*'from'"):
        build({"billing": {"transport": "smtp", "host": "h", "from": ""}}, mail_mailer="billing")
    # ... so it falls back to MAIL_FROM_ADDRESS, as an absent one does
    mailers = build(
        {"billing": {"transport": "smtp", "host": "h", "from": ""}}, mail_mailer="billing", mail_from_address="s@x.co"
    )
    assert mailers.get().sender == "s@x.co"


def test_empty_sender_of_a_non_delivering_mailer_is_none() -> None:
    mailers = build({"m": {"transport": "memory", "from": ""}}, mail_mailer="m", mail_from_address="")
    assert mailers.get().sender is None
    assert build(mail_mailer="memory", mail_from_address="").get().sender is None


def test_failover_with_empty_from_and_no_mail_from_address_has_no_fallback_sender() -> None:
    members = {"a": {"transport": "smtp", "host": "h", "from": "a@x.co"}}
    mailers = build({**members, "main": failover("a", **{"from": ""})}, mail_mailer="main", mail_from_address="")
    assert mailers.get().sender is None  # its member sends from its own address


# --- fix round 1 ---------------------------------------------------------------------------------


def test_settings_mode_smtp_without_from_address_refused_at_build(settings: Settings, fresh_process: None) -> None:
    broken = settings.model_copy(update={"mail_mailer": "smtp", "mail_host": "smtp.example.com"})
    with pytest.raises(ConfigurationError, match="MAIL_FROM_ADDRESS"):
        Bast(features=["mail"], settings=broken)


def test_config_mode_mailer_without_from_names_the_mailer() -> None:
    with pytest.raises(ConfigurationError, match=r"'billing'.*'from'.*MAIL_FROM_ADDRESS"):
        build({"billing": {"transport": "smtp", "host": "h"}}, mail_mailer="billing")


def test_config_mode_mailer_without_from_uses_mail_from_address() -> None:
    mailers = build(
        {"billing": {"transport": "smtp", "host": "h"}, "own": {"transport": "smtp", "host": "h", "from": "o@x.co"}},
        mail_mailer="billing",
        mail_from_address="shop@example.com",
    )
    assert mailers.get("billing").sender == "shop@example.com"
    assert mailers.get("own").sender == "o@x.co"


def test_console_and_memory_need_no_sender() -> None:
    mailers = build({"c": {"transport": "console"}, "m": {"transport": "memory"}}, mail_mailer="c")
    assert mailers.get("c").sender is None and mailers.get("m").sender is None


def test_failover_resolves_its_own_fallback_sender() -> None:
    members = {"a": {"transport": "smtp", "host": "h", "from": "a@x.co"}}
    own = build({**members, "main": failover("a", **{"from": "own@x.co"})}, mail_mailer="main")
    assert own.get().sender == "own@x.co"
    env = build({**members, "main": failover("a")}, mail_mailer="main", mail_from_address="env@x.co")
    assert env.get().sender == "env@x.co"  # not the first member's
    assert build({**members, "main": failover("a")}, mail_mailer="main").get().sender is None  # a fallback, not required


def test_cycle_error_names_the_first_mailer_in_the_cycle() -> None:
    with pytest.raises(ConfigurationError, match=r"failover mailer 'a' forms a cycle: a -> b -> a") as info:
        build({"main": failover("a"), "a": failover("b"), "b": failover("a")}, mail_mailer="main")
    assert "'main'" not in str(info.value)


def test_wrongly_typed_mailers_never_echoed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    _write_mail_config(tmp_path, 'mailers = ["re_LEAKED_KEY"]\n')
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigurationError, match="list") as info:
        load_mail_config()
    assert "LEAKED_KEY" not in str(info.value)


def test_broken_entry_point_names_mailer_and_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        name = "postmark"

        def load(self) -> Any:
            raise ImportError("No module named 'postmark_sdk' (token=SECRET)")

    monkeypatch.setattr(importlib.metadata, "entry_points", lambda **_: [Broken()])
    with pytest.raises(ConfigurationError, match=r"'pm'.*'postmark'.*ImportError") as info:
        build({"pm": {"transport": "postmark"}}, mail_mailer="pm")
    assert "SECRET" not in str(info.value)


# --- SES credentials: static keys, or AWS's chain -----------------------------------------------------


@pytest.fixture
def no_aws(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    for name in [n for n in os.environ if n.startswith(("AWS_", "SES_"))]:
        monkeypatch.delenv(name)
    (tmp_path / "config").write_text("")
    (tmp_path / "credentials").write_text("")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


def test_ses_without_keys_or_chain_credentials_is_named_at_startup_in_settings_mode(no_aws: None) -> None:
    with pytest.raises(ConfigurationError) as info:
        build(mail_mailer="ses", ses_region="eu-west-1", mail_from_address=FROM)
    assert "SES_KEY" in str(info.value) and "SES_SECRET" in str(info.value) and "profile" in str(info.value)


def test_ses_without_keys_or_chain_credentials_is_named_at_startup_in_config_mode(no_aws: None) -> None:
    with pytest.raises(ConfigurationError, match=r"Mailer 'main'.*SES_KEY.*profile"):
        build({"main": {"transport": "ses", "region": "eu-west-1", "from": FROM}}, mail_mailer="main")


def test_ses_settings_mode_uses_the_chain_and_the_profile(no_aws: None, tmp_path: Any) -> None:
    (tmp_path / "credentials").write_text("[mailer]\naws_access_key_id = AKIAPROFILEKEY00000\naws_secret_access_key = s3cr3t\n")
    mailers = build(mail_mailer="ses", ses_region="eu-west-1", ses_profile="mailer", mail_from_address=FROM)
    assert mailers.get().transport.region == "eu-west-1"  # type: ignore[attr-defined]
    with pytest.raises(ConfigurationError, match="'ghost'"):
        build(mail_mailer="ses", ses_region="eu-west-1", ses_profile="ghost", mail_from_address=FROM)


def test_ses_settings_mode_one_static_half_is_named(no_aws: None) -> None:
    with pytest.raises(ConfigurationError, match="SES_SECRET"):
        build(mail_mailer="ses", ses_key="AK", ses_region="eu-west-1", mail_from_address=FROM)


def test_ses_profile_with_static_keys_is_refused_in_settings_mode(no_aws: None) -> None:
    with pytest.raises(ConfigurationError, match=r"SES_PROFILE.*SES_KEY"):
        build(mail_mailer="ses", ses_key="AK", ses_secret=SecretStr("S"), ses_profile="p", ses_region="eu-west-1", mail_from_address=FROM)


def test_mail_config_without_mailers_says_to_define_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    _write_mail_config(tmp_path, "x = 1\n")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigurationError) as info:
        load_mail_config()
    assert str(info.value) == "config/mail.py: define mailers, a dict of mailer name to its options"


def test_mail_config_with_mailers_of_the_wrong_type_names_the_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    _write_mail_config(tmp_path, "mailers = ['a']\n")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigurationError, match="define mailers, a dict of mailer name to its options, got a list"):
        load_mail_config()


def test_mailer_secrets_may_be_a_secretstr_or_none() -> None:
    """What the documented config/mail.py passes: the settings' SecretStr itself, or None when unset."""
    from pydantic import SecretStr

    from bast.mail.mailers import build_mailers
    from bast.settings import Settings

    secret = "mailgun-api-key-abcdef-123456"
    built = build_mailers(
        Settings(mail_mailer="m"),
        {"m": {"transport": "mailgun", "domain": "mg.example.com", "secret": SecretStr(secret), "from": "a@example.com"}},
    )
    assert built.get("m").transport._secret == secret  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(ConfigurationError, match="'secret'"):
        build_mailers(
            Settings(mail_mailer="m"),
            {"m": {"transport": "mailgun", "domain": "mg.example.com", "secret": None, "from": "a@example.com"}},
        )
