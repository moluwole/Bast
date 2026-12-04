"""Named mailers: a transport plus the default from address, built once at startup.

Without `config/mail.py` only the mailer `MAIL_MAILER` names is built, from the settings (console,
memory, smtp, mailgun, resend, ses). With it, every mailer in `mailers` is built::

    # config/mail.py
    from bast.settings import get_settings

    settings = get_settings()  # the environment and .env (os.environ alone would miss .env)

    mailers = {
        "mailgun": {"transport": "mailgun", "domain": "mg.example.com", "secret": settings.mailgun_secret.get_secret_value(), "from": "Shop <shop@example.com>"},
        "smtp": {"transport": "smtp", "host": "smtp.example.com"},
        "main": {"transport": "failover", "mailers": ["mailgun", "smtp"]},
    }

and `MAIL_MAILER` names the default. A missing extra, credential, unknown transport or default, or a
failover that names itself, an unknown mailer or forms a cycle raises ConfigurationError at startup.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import SecretStr

from bast._address import check_address
from bast.errors import ConfigurationError
from bast.mail.transport import Transport, transport_factory
from bast.mail.transports.http import is_safe_endpoint
from bast.settings import Settings

logger = logging.getLogger("bast.mail")

FAILOVER = "failover"
NON_DELIVERING = frozenset({"console", "memory"})
"""The transports that send nothing, so need no from address."""
_RESERVED_OPTIONS = frozenset({"transport", "from"})


@dataclass(frozen=True)
class Mailer:
    name: str
    transport: Transport
    sender: str | None
    """The default from address; a message's own `sender` overrides it."""


class Mailers:
    """Every named mailer, and which one is the default.

    The transports belong to this object: `close()` releases them. A transport must work from any
    event loop, one after another (an app's loop, a worker's `asyncio.run`): the built-in HTTP
    transports re-open their client when the running loop is not the one that created it."""

    def __init__(self, mailers: Mapping[str, Mailer], default: str) -> None:
        self._mailers = dict(mailers)
        self.default = default

    def __repr__(self) -> str:
        return f"Mailers(default={self.default!r}, mailers={list(self._mailers)!r})"

    def get(self, name: str | None = None) -> Mailer:
        """The mailer `name`, or the default (`MAIL_MAILER`) for None."""
        key = self.default if name is None else name
        try:
            return self._mailers[key]
        except KeyError:
            raise ConfigurationError(f"Unknown mailer {key!r} (defined: {', '.join(self._mailers)})") from None

    async def close(self) -> None:
        """Close every transport; one that fails to close is logged and does not stop the rest."""
        for name, mailer in self._mailers.items():
            try:
                await mailer.transport.close()
            except Exception:
                logger.exception("Could not close the %r mailer", name)


def build_mailers(settings: Settings, config: dict[str, dict[str, Any]] | None) -> Mailers:
    """Build the mailers at startup (see the module docstring); ConfigurationError for any problem."""
    default = settings.mail_mailer
    if config is None:
        transport_name, options, sender = _from_settings(settings, default)
        return Mailers({default: _build_one(default, transport_name, options, sender)}, default)

    if default not in config:
        raise ConfigurationError(
            f"MAIL_MAILER={default} names no mailer in config/mail.py (defined: {', '.join(config) or 'none'}): "
            "set MAIL_MAILER to one of them"
        )
    for name, entry in config.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("transport"), str):  # type: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"config/mail.py: mailer {name!r} needs a 'transport' name, such as \"smtp\"")
    _check_failovers(config)

    built: dict[str, Mailer] = {}
    for name, entry in config.items():
        if entry["transport"] != FAILOVER:
            options = {k: v for k, v in entry.items() if k not in _RESERVED_OPTIONS}
            built[name] = _build_one(name, entry["transport"], options, lambda e=entry: _sender(name, e, settings))
    for name in config:  # a failover's members are all built (or built first: failovers may nest)
        _build_failover(name, config, built, settings)
    return Mailers({name: built[name] for name in config}, default)


def _address(value: str | None) -> str | None:
    """`value`, or None when it is empty or blank: an empty `from` or MAIL_FROM_ADDRESS is no address."""
    return value if value is not None and value.strip() else None


def _check_from(sender: str, what: str) -> None:
    """ConfigurationError naming `what` (never quoting `sender`) unless `sender` is an address
    (`shop@example.com` or `Shop <shop@example.com>`), by the rule every message address follows."""
    try:
        check_address("from", sender)
    except ValueError:
        raise ConfigurationError(
            f"{what} is not a valid address: give one such as name@domain.test or Name <name@domain.test>"
        ) from None


def _sender(name: str, entry: Mapping[str, Any], settings: Settings, *, required: bool = True) -> str | None:
    """The mailer's own `from`, else MAIL_FROM_ADDRESS; a delivering mailer must have one (unless not
    `required`: a failover's is only a fallback). Either is checked to be an address."""
    own = entry.get("from")
    if own is not None and not isinstance(own, str):
        raise ConfigurationError(f"config/mail.py: the 'from' of mailer {name!r} must be an address")
    own = _address(own)
    if own is not None:
        _check_from(own, f"config/mail.py: the 'from' of mailer {name!r}")
        return own
    sender = _address(settings.mail_from_address)
    if sender is not None:
        _check_from(sender, f"MAIL_FROM_ADDRESS (the from address of mailer {name!r})")
    if sender is None and required and entry["transport"] not in NON_DELIVERING:
        raise ConfigurationError(
            f"config/mail.py: mailer {name!r} has no sender: add 'from' to it, or set MAIL_FROM_ADDRESS"
        )
    return sender


def _build_one(
    name: str, transport_name: str, options: Mapping[str, Any], sender: str | Callable[[], str | None] | None
) -> Mailer:
    """Build the transport first (its errors name what is missing), then resolve the sender."""
    try:
        factory = transport_factory(transport_name)
    except ConfigurationError as error:
        raise ConfigurationError(f"Mailer {name!r}: {error}") from None
    except Exception as error:  # an entry point that cannot be loaded (a broken plugin)
        raise ConfigurationError(
            f"Mailer {name!r}: the transport {transport_name!r} could not be loaded ({type(error).__name__}): "
            "check the package that provides it is installed correctly"
        ) from None
    try:
        transport = factory(options)
    except ConfigurationError as error:
        raise ConfigurationError(f"Mailer {name!r}: {error}") from None
    return Mailer(name, transport, sender() if callable(sender) else sender)


def _build_failover(
    name: str, config: dict[str, dict[str, Any]], built: dict[str, Mailer], settings: Settings
) -> Mailer:
    from bast.mail.transports.failover import FailoverTransport

    if name in built:
        return built[name]
    entry = config[name]
    members = [_build_failover(member, config, built, settings) for member in entry["mailers"]]
    # Its own `from`, else MAIL_FROM_ADDRESS, is only a fallback for members without one: every
    # delivering member has its own (or startup stopped), so a failover never needs one itself.
    sender = _sender(name, entry, settings, required=False)
    transport = FailoverTransport([(m.name, m.transport) for m in members], senders={m.name: m.sender for m in members})
    mailer = Mailer(name, transport, sender)
    built[name] = mailer
    return mailer


def _check_failovers(config: dict[str, dict[str, Any]]) -> None:
    """Every failover names a non-empty list of defined mailers, never itself, and no chain loops."""
    for name, entry in config.items():
        if entry["transport"] != FAILOVER:
            continue
        members: object = entry.get("mailers")
        if not isinstance(members, list) or not members or not all(isinstance(m, str) for m in members):  # type: ignore[reportUnknownVariableType]
            raise ConfigurationError(
                f"config/mail.py: failover mailer {name!r} needs 'mailers', a list of mailer names, "
                'such as ["mailgun", "smtp"]'
            )
        for member in members:  # type: ignore[reportUnknownVariableType]
            if member == name:
                raise ConfigurationError(f"config/mail.py: failover mailer {name!r} names itself in 'mailers'")
            if member not in config:
                raise ConfigurationError(
                    f"config/mail.py: failover mailer {name!r} names the unknown mailer {member!r} "
                    f"(defined: {', '.join(config)})"
                )

    def walk(name: str, path: list[str]) -> None:
        entry = config[name]
        if entry["transport"] != FAILOVER:
            return
        for member in entry["mailers"]:
            if member in path:
                loop = [*path[path.index(member) :], member]
                raise ConfigurationError(
                    f"config/mail.py: failover mailer {loop[0]!r} forms a cycle: {' -> '.join(loop)}"
                )
            walk(member, [*path, member])

    for name in config:
        walk(name, [name])


def _secret(value: SecretStr | None) -> str | None:
    return value.get_secret_value() if value is not None else None


def _from_settings(settings: Settings, name: str) -> tuple[str, dict[str, Any], str | None]:
    """(transport, options, from address) of built-in mailer `name`, read from the settings."""
    transport, options, sender = _settings_options(settings, name)
    if sender is None and transport not in NON_DELIVERING:
        raise ConfigurationError(f"MAIL_MAILER={name} needs MAIL_FROM_ADDRESS (set it in the environment or .env)")
    return transport, options, sender


def _settings_options(settings: Settings, name: str) -> tuple[str, dict[str, Any], str | None]:
    sender = _address(settings.mail_from_address)
    if sender is not None:
        _check_from(sender, "MAIL_FROM_ADDRESS")
    match name:
        case "console" | "memory":
            return name, {}, sender
        case "smtp":
            _need(name, {"MAIL_HOST": settings.mail_host})
            return (
                name,
                {
                    "host": settings.mail_host,
                    "port": settings.mail_port,
                    "username": settings.mail_username,
                    "password": _secret(settings.mail_password),
                },
                sender,
            )
        case "mailgun":
            _need(name, {"MAILGUN_DOMAIN": settings.mailgun_domain, "MAILGUN_SECRET": settings.mailgun_secret})
            if settings.mailgun_endpoint and not is_safe_endpoint(settings.mailgun_endpoint):
                raise ConfigurationError(
                    "MAILGUN_ENDPOINT must be an https URL (plain http only to localhost, 127.0.0.1 or ::1): "
                    "the API key would travel in the clear"
                )
            return (
                name,
                {
                    "domain": settings.mailgun_domain,
                    "secret": _secret(settings.mailgun_secret),
                    "endpoint": settings.mailgun_endpoint,
                },
                sender,
            )
        case "resend":
            _need(name, {"RESEND_KEY": settings.resend_key})
            return name, {"key": _secret(settings.resend_key)}, sender
        case "ses":
            _need(name, {"SES_REGION": settings.ses_region})
            if settings.ses_key or settings.ses_secret:  # static keys: both; neither means AWS's credential chain
                _need(name, {"SES_KEY": settings.ses_key, "SES_SECRET": settings.ses_secret})
            return (
                name,
                {
                    "key": settings.ses_key,
                    "secret": _secret(settings.ses_secret),
                    "region": settings.ses_region,
                    "profile": settings.ses_profile,
                },
                sender,
            )
        case _:
            raise ConfigurationError(
                f"MAIL_MAILER={name} is not a built-in mailer (console, memory, smtp, mailgun, resend, ses): "
                "define it in config/mail.py"
            )


def _need(name: str, values: Mapping[str, object]) -> None:
    missing = [variable for variable, value in values.items() if not value]
    if missing:
        raise ConfigurationError(
            f"MAIL_MAILER={name} needs {', '.join(missing)} (set {'it' if len(missing) == 1 else 'them'} "
            "in the environment or .env)"
        )
