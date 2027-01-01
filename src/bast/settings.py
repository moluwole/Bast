"""Application settings, read from plain environment variables and a `.env` file in the working directory.

Real environment variables override `.env`. Every setting is optional: each module checks the ones it needs."""

import json
import math
import os
import re
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, Self, cast, get_args
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import (
    AfterValidator,
    BeforeValidator,
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core.core_schema import ErrorType
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    SettingsError,
)

from bast._client import ProxyHeader, parse_trusted
from bast._net import is_safe_endpoint
from bast.errors import ConfigurationError


DEFAULT_APP_URL: Final = "http://127.0.0.1:8000"

DEFAULT_DELETE_MODE: Final[Literal["soft", "hard"]] = "hard"
"""`Settings.delete_mode`'s default (`DELETE_MODE` unset). The code, the tests and the docs read it from here."""

MAX_LOCK_TIMEOUT: Final = 2_147_483
"""The longest `DATABASE_LOCK_TIMEOUT` (seconds) every supported database accepts: SQL Server's LOCK_TIMEOUT and
Postgres' lock_timeout are 32-bit milliseconds."""


class _Refused(ValueError):
    """A refusal Bast's own validators below write: its text names the rule, never the value, so a refused setting
    shows it as it is. Any other `ValueError` raised while the settings are read (a library's, an app subclass's)
    may quote the value, and is shown as a fixed rule instead (`_refusal`)."""


def _lock_timeout(value: float | None) -> float | None:
    if value is not None and not (math.isfinite(value) and 0 < value <= MAX_LOCK_TIMEOUT):
        raise _Refused(f"DATABASE_LOCK_TIMEOUT must be a finite number of seconds above 0 and at most {MAX_LOCK_TIMEOUT}")
    return value


def _trusted_proxies(value: str) -> str:
    try:
        parse_trusted(value)
    except ValueError:
        pass
    else:
        return value
    # raised outside the `except`: parse_trusted's message quotes the entry
    raise _Refused("each entry must be an IP address or network (such as 10.0.0.1 or 10.0.0.0/8)")


def _verification_url(value: str | None) -> str | None:
    if value is None:
        return None
    if value.count("{token}") != 1:
        raise _Refused("EMAIL_VERIFICATION_URL must contain {token} exactly once")
    # The link carries a token that proves an address: never a relative link, another scheme, or plain http
    # to anything but this machine.
    if not is_safe_endpoint(value):
        raise _Refused(
            "EMAIL_VERIFICATION_URL must be an absolute https URL (plain http only to localhost, 127.0.0.1 or ::1)"
        )
    return value


_AMBIGUOUS_REDIS_URL: Final = (
    "has an @ after the host: percent-encode #, /, ? and @ in the user name and password, and write an @ in a "
    "path or an option as %40 (urllib.parse.quote)"
)

_UNREADABLE_REDIS_URL: Final = (
    "must be a Redis URL that redis-py can read: redis://, rediss:// or unix://, with a numeric port and valid options"
)


def _redis_url(value: SecretStr | None) -> SecretStr | None:
    """`REDIS_URL` read as the Redis client reads it (redis-py's own `parse_url`), when redis is installed: a URL it
    cannot read is refused here, by name, rather than when a feature connects, where redis-py's message quotes part
    of it (`redis://u:pw#x@h` reads as port "pw", the start of the password)."""
    if value is None:
        return None
    after_host: str | None = None
    try:
        after_host = urlsplit(value.get_secret_value())._replace(scheme="", netloc="").geturl()
    except ValueError:  # urllib's messages quote the host and user part, password included
        pass
    if after_host is None:  # raised outside the `except`: nothing holding the URL is chained to it
        raise _Refused(_UNREADABLE_REDIS_URL)
    if "@" in after_host:
        # an `@` after the host: an unencoded `#`, `/` or `?` in the password ended the authority early, so the
        # client would read part of the password as the host or port and show it in a connection error
        raise _Refused(_AMBIGUOUS_REDIS_URL)
    try:
        from redis.connection import parse_url  # pyright: ignore[reportUnknownVariableType]  (untyped options dict)
    except ImportError:  # no Redis client installed: no feature can connect with it
        return value
    try:
        parse_url(value.get_secret_value())
    except Exception:  # redis-py raises ValueError, urllib its own: none of their text is kept
        pass
    else:
        return value
    raise _Refused(_UNREADABLE_REDIS_URL)  # outside the `except`: nothing holding the URL is chained to it


def _usage_limit(value: Decimal | None) -> Decimal | None:
    if value is not None and not (value.is_finite() and value >= 0):
        raise _Refused("must be zero or more")
    return value


def _empty_is_unset(value: object) -> object:
    """An empty value (`GRAPHQL_IDE=`, `EMAIL_VERIFICATION_URL=`) reads as unset rather than as an invalid one."""
    return None if isinstance(value, str) and not value.strip() else value


def _is_blank(value: str | None) -> bool:
    """Empty, or only whitespace: what Coolify and docker-compose give a variable that is declared but unset."""
    return value is not None and not value.strip()


def _comma_list(value: object) -> object:
    """`A, B,` (a comma-separated string, as an environment variable gives it) reads as `["A", "B"]`: items trimmed,
    empties dropped. A string starting with `[` is read as a JSON list of strings instead (ValueError otherwise)."""
    if not isinstance(value, str):
        return value
    items: object = value.split(",")
    if value.strip().startswith("["):
        try:
            items = json.loads(value)
        except ValueError:
            raise _Refused("a value starting with '[' must be a JSON list of strings") from None
        if not isinstance(items, list) or not all(isinstance(item, str) for item in cast("list[object]", items)):
            raise _Refused("a value starting with '[' must be a JSON list of strings")
    return [item.strip() for item in cast("list[str]", items) if item.strip()]


_ERROR_CODE_VALUE: Final = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,63}")


def _error_codes(value: dict[str, str]) -> dict[str, str]:
    """Each key must be a code Bast answers with (`bast.errors.BAST_ERROR_CODES`), so a typo is refused at startup
    rather than leaving the code unchanged; each value 1-64 characters, a letter first, then letters, digits and
    `_ . : -`."""
    from bast.errors import BAST_ERROR_CODES

    if set(value) - BAST_ERROR_CODES:
        raise _Refused(
            f"names a code Bast does not answer with; the codes that can be renamed are "
            f"{', '.join(sorted(BAST_ERROR_CODES))}"
        )
    if not all(_ERROR_CODE_VALUE.fullmatch(public) for public in value.values()):
        raise _Refused("each code shown must be 1-64 characters: a letter, then letters, digits and _ . : -")
    return value


AUTH_PROTECTIONS: Final = ("EMAIL_VERIFICATION", "LOGIN_LOCKOUT_ATTEMPTS", "SESSION_MAX_AGE")
"""The sign-in protections `bast.auth.protections` holds an app to outside `APP_ENV=local` and `test`, by setting."""


def _app_env(value: object) -> object:
    """`APP_ENV` trimmed and in lower case; empty reads as unset, which is `production`."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return "production"
    return value.strip().lower() if isinstance(value, str) else value


def _auth_protections(value: list[str]) -> list[str]:
    """Each name must be one of `AUTH_PROTECTIONS`, exactly as the start-up refusal prints it."""
    if any(name not in AUTH_PROTECTIONS for name in value):
        raise _Refused(f"names something that is not a sign-in protection; the names are {', '.join(AUTH_PROTECTIONS)}")
    return value


ERROR_REPORT_ITEMS: Final = ("exception_messages", "log_arguments", "source_lines", "actor_ids", "server_name")
"""What `ERROR_REPORTS_INCLUDE` may add to an error event (`bast.error_reports.event.Include`)."""


def _error_report_items(value: list[str]) -> list[str]:
    if any(name not in ERROR_REPORT_ITEMS for name in value):
        raise _Refused(f"names something that cannot be added; the names are {', '.join(ERROR_REPORT_ITEMS)}")
    return value


def _lower_case(value: object) -> object:
    """A header name in any case (`TRUSTED_PROXY_HEADER=Forwarded`), checked against its choices in lower case."""
    return value.lower() if isinstance(value, str) else value


CommaList = Annotated[list[str], NoDecode, BeforeValidator(_comma_list)]
"""A list setting that takes a comma-separated string or a JSON list from the environment, or a list."""


def _refusal(exc: ValidationError) -> str:
    """Each refused setting as `NAME: rule`. Only the first part of an error's location is kept: the rest (a key
    of a JSON object, a list index) comes from the value. Pydantic's messages hold no input; Bast's own validators
    above never quote one. A check of several settings (no location) names them in its rule."""
    lines: list[str] = []
    for error in exc.errors(include_url=False, include_input=False):
        rule = _rule(error["type"], error["msg"], error.get("ctx", {}))
        line = f"{str(error['loc'][0]).upper()}: {rule}" if error["loc"] else rule
        if line not in lines:
            lines.append(line)
    return "; ".join(lines)


_BUILT_IN_ERRORS: Final = frozenset(get_args(ErrorType))
"""pydantic's own error types. Most of their messages state the rule alone (`Input should be a valid integer`)."""

_FROM_THE_INPUT: Final = frozenset({"error", "tag", "attribute"})
"""The context a pydantic message takes from the input itself: a parser's error text (`invalid character: found `Z`
at 0`), a union's tag, an attribute name. A message built with any of them may quote the value."""

_WITHHELD_RULE: Final = "is not a valid value"


def _rule(kind: str, message: str, context: dict[str, Any]) -> str:
    """The rule an error states: a refusal Bast wrote, or a pydantic message that takes nothing from the input. Any
    other text (a library's or an app subclass's `ValueError`, an assertion, a custom pydantic error, a pydantic
    message quoting part of the input) may quote the value and is withheld."""
    if kind in ("value_error", "assertion_error"):
        refused = isinstance(context.get("error"), _Refused)
        return message.removeprefix("Value error, ") if refused else _WITHHELD_RULE
    if kind in _BUILT_IN_ERRORS and not _FROM_THE_INPUT & context.keys():
        return message
    return _WITHHELD_RULE


_UNREADABLE_DOTENV: Final = ".env is not valid UTF-8"

_DECODED_FIELD: Final = re.compile(r'field "(\w+)"')


def _decode_refusal(exc: SettingsError) -> str:
    """pydantic-settings' refusal of a JSON setting (`ERROR_CODES={...`) that is not JSON, by name: its own text
    names the field, and its chained JSON error holds the whole value."""
    match = _DECODED_FIELD.search(str(exc))
    return f"{match.group(1).upper()}: not valid JSON" if match else "a setting could not be read"


DEFAULT_CSP: Final = "default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"
"""The default `Content-Security-Policy` of a page (`VIEWS_CSP`)."""


class Settings(BaseSettings):
    """The app's settings: one field per environment variable (`DATABASE_URL` is `database_url`).

    Read from the environment and a `.env` file in the working directory; real environment
    variables win. Every setting is optional here; each feature checks the ones it needs at start-up.
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    if not TYPE_CHECKING:  # type checkers keep pydantic's keyword signature of `Settings(...)`

        def __init__(self, *args: Any, **values: Any) -> None:
            """Read the settings; any refusal is a `ConfigurationError` that names the variables and the rule each
            broke, never a value (secrets such as passwords in URLs live here), with no exception chained to it."""
            refusal: str | None = None
            try:
                super().__init__(*args, **values)
            except ValidationError as exc:
                refusal = _refusal(exc)
            except SettingsError as exc:
                refusal = _decode_refusal(exc)
            except UnicodeDecodeError:  # its `object` and repr hold the whole file
                refusal = _UNREADABLE_DOTENV
            if refusal is not None:  # raised outside the `except`, so nothing holding the value is chained to it
                del args, values  # nor kept in this frame, whose locals an error tracker records
                raise ConfigurationError(f"Invalid settings (values withheld): {refusal}")

    app_name: str = "Bast"
    app_key: SecretStr | None = None
    app_key_next: SecretStr | None = None
    """A staged APP_KEY (`APP_KEY_NEXT`): it only verifies and decrypts, so servers can learn it before it is promoted."""
    app_key_previous: SecretStr | None = None
    """Retired keys (`APP_KEY_PREVIOUS`, comma-separated) that still verify and decrypt; `bast.keys` parses them."""
    app_env: Annotated[str, BeforeValidator(_app_env)] = "production"
    """Where the app runs (`APP_ENV`): `local` (a developer's machine; `panther new` writes it into `.env`), `test`
    (a test suite; `bast.testing` sets it), or anything else, such as `production` or `staging`. Unset or empty, it
    is `production`. Only `local` and `test` skip the sign-in protections check (`AUTH_PROTECTIONS_OFF`)."""
    auth_protections_off: Annotated[CommaList, AfterValidator(_auth_protections)] = []
    """The sign-in protections the app leaves off on purpose outside `APP_ENV=local` and `test`
    (`AUTH_PROTECTIONS_OFF`, comma-separated): any of `EMAIL_VERIFICATION`, `LOGIN_LOCKOUT_ATTEMPTS`,
    `SESSION_MAX_AGE`. With the `auth` feature, start-up refuses an app whose email verification is `off`, whose
    lockout is 0 or whose sign-in cap is unset, while it serves an action that protection guards
    (`bast.auth.protections`), unless this names the setting; each one left off that guards one is logged."""
    audit_client_address: Literal["keep", "truncate", "drop"] = "truncate"
    """What the audit log and the change log keep of the caller's address (`AUDIT_CLIENT_ADDRESS`): `truncate` (the
    default) its network, IPv4 /24 and IPv6 /48; `keep` all of it; `drop` none. Only what is stored: the doors, the rate
    limiter and `ctx.client_address` still see the whole address."""
    audit_user_agent: Literal["keep", "drop"] = "keep"
    """Whether the change log keeps the caller's `User-Agent` (`AUDIT_USER_AGENT`)."""
    audit_retention_days: int = Field(default=365, ge=0)
    """Days an audit log entry is kept (`AUDIT_RETENTION_DAYS`), 0 for ever: the cut-off `panther audit:prune` uses.
    Nothing is deleted until that command runs."""
    change_log_retention_days: int = Field(default=365, ge=0)
    """Days a change log entry is kept (`CHANGE_LOG_RETENTION_DAYS`), 0 for ever: the cut-off
    `panther audit:prune --change-log` uses. Nothing is deleted until that command runs."""
    debug: bool = False
    log_exception_messages: bool = False
    """Whether a log line Bast's formatters write for an exception holds the exception's message
    (`LOG_EXCEPTION_MESSAGES`): off by default, a traceback has each exception's class and frames but never its
    text, which can quote a row, an address or a token. `bast.logging.JsonFormatter` and `TextFormatter` read it."""
    database_url: str | None = None
    database_pool_size: int = Field(default=5, ge=1)
    """Connections each server database's pool keeps open (SQLite keeps its own pool)."""
    database_max_overflow: int = Field(default=10, ge=0)
    """Extra connections the pool may open under load, beyond `database_pool_size`."""
    database_pool_recycle: int = Field(default=1800, ge=-1)
    """Seconds after which a pooled connection is replaced, -1 for never (below MySQL's `wait_timeout` and proxy idle limits)."""
    database_pool_timeout: float = Field(default=30, gt=0, allow_inf_nan=False)
    """Seconds a request waits for a pooled connection before it fails (`DATABASE_POOL_TIMEOUT`)."""
    database_pool_pre_ping: bool = True
    """Test a pooled connection before use and replace it if the server dropped it."""
    database_lock_timeout: Annotated[float | None, AfterValidator(_lock_timeout)] = None
    """Seconds a statement may wait on a lock before it fails (`DATABASE_LOCK_TIMEOUT`); unset: the database's own
    default (SQL Server waits forever). MySQL and MariaDB round up to whole seconds."""
    error_reporters: CommaList = ["sentry"]
    """Where the app's errors are sent (`ERROR_REPORTERS`, comma-separated): `sentry`, `otel` (OpenTelemetry), `memory`
    (for tests), or a name given to `bast.error_reports.register_error_reporter`. `sentry` is off until `SENTRY_DSN` is
    set; `[]` is none."""
    sentry_dsn: SecretStr | None = None
    """The project the `sentry` error reporter sends to (`SENTRY_DSN`), at Sentry or a server that takes its events."""
    sentry_environment: str | None = None
    """The environment named in every error event, for every reporter (`SENTRY_ENVIRONMENT`); unset: `APP_ENV`."""
    sentry_release: str | None = None
    """The release named in every error event, for every reporter (`SENTRY_RELEASE`), such as a version or a commit."""
    error_reports_include: Annotated[CommaList, AfterValidator(_error_report_items)] = []
    """What error events hold besides the defaults (`ERROR_REPORTS_INCLUDE`, comma-separated), any of
    `ERROR_REPORT_ITEMS`; each may be personal data. Nothing else can be added."""
    error_reports_window: float = Field(default=60, ge=0, allow_inf_nan=False)
    """Seconds in which one error, from one line of code, is sent once (`ERROR_REPORTS_WINDOW`): repeats are counted,
    and the next event says how many. `0` sends every one."""
    error_reports_loggers: CommaList = []
    """The app's own loggers whose message templates may be in an event (`ERROR_REPORTS_LOGGERS`, comma-separated),
    each with the loggers under it. Another logger's message is left out: it may be an f-string with a value in it."""
    ready_timeout: float = Field(default=2, gt=0, allow_inf_nan=False)
    """Seconds `/ready` waits for its dependency checks before it answers 503 (`READY_TIMEOUT`)."""
    access_token_ttl: int = 900
    refresh_token_ttl: int = 2_592_000
    session_max_age: int | None = Field(default=None, ge=60)
    """Seconds a bearer-token sign-in (`Login` without `remember`, and `Register`) may last however its refresh
    token is rotated (`SESSION_MAX_AGE`); unset, a sign-in lasts while its refresh token keeps being rotated. Each
    refresh token still lasts at most `REFRESH_TOKEN_TTL`. The cookie sign-in keeps `SESSION_ABSOLUTE_TIMEOUT`."""
    remember_session_max_age: int | None = Field(default=None, ge=60)
    """Seconds a sign-in with `remember` may last (`REMEMBER_SESSION_MAX_AGE`): a `Login(remember=True)`'s chain of
    refresh tokens, and the cookie sign-in's persistent cookie and session. Unset, a remembered token sign-in falls back
    to `SESSION_MAX_AGE` (remember never lifts a cap), and a remembered cookie session lasts
    `SESSION_ABSOLUTE_TIMEOUT`. A remembered cookie session is exempt from `SESSION_IDLE_TIMEOUT`."""
    login_lockout_attempts: int = Field(default=0, ge=0)
    """Password attempts one subject may make in `LOGIN_LOCKOUT_WINDOW` before it is locked out
    (`LOGIN_LOCKOUT_ATTEMPTS`); 0 (the default) for no lockout. Needs `rate_limits`."""
    login_lockout_window: int = Field(default=900, ge=1)
    """Seconds over which `LOGIN_LOCKOUT_ATTEMPTS` are counted, from a subject's first attempt (`LOGIN_LOCKOUT_WINDOW`)."""
    login_lockout_duration: int = Field(default=900, ge=1)
    """Seconds a locked-out subject is refused (`LOGIN_LOCKOUT_DURATION`)."""
    login_lockout_by: Literal["email_and_address", "email"] = "email_and_address"
    """What a lockout counts (`LOGIN_LOCKOUT_BY`): `email_and_address`, per email and client address, with an
    email-only ceiling of four times `LOGIN_LOCKOUT_ATTEMPTS` (a stranger at one address can lock only that
    address out); `email`, per email alone (anyone can then keep a known address locked out)."""
    register_organization: Literal["required", "off"] = "required"
    """What `register` does with the `organizations` feature on (`REGISTER_ORGANIZATION`): `required` (the default)
    serves `Register`, which takes `organization_name` and creates the organization and its owner membership; `off`
    serves the user-only `RegisterWithoutOrganizations` under the same name, path and GraphQL field, for apps whose
    onboarding creates the organization later. No effect without `organizations` (sign-up is user-only then)."""
    email_verification: Literal["off", "optional", "required"] = "off"
    """Email verification (`EMAIL_VERIFICATION`, the `auth` feature with `mail`): `off`; `optional` (a
    verification email is sent, nothing is blocked); `required` (an unverified user cannot sign in)."""
    email_verification_url: Annotated[str | None, BeforeValidator(_empty_is_unset), AfterValidator(_verification_url)] = None
    """The link mailed to verify an address (`EMAIL_VERIFICATION_URL`): an absolute https URL (plain http only to
    localhost, 127.0.0.1 or ::1) containing `{token}` exactly once; unset (or empty), the mail carries the token alone."""
    email_verification_ttl: int = Field(default=86400, ge=60)
    """Seconds a verification token stays valid (`EMAIL_VERIFICATION_TTL`, a day; at least 60)."""
    mcp_token_default_ttl_days: int = Field(default=90, ge=1, le=3650)
    """Days a personal MCP token lasts when it is created without `expires_in_days` (1-3650; every token expires)."""
    mcp_token_max_per_user: int = Field(default=25, ge=1, le=1000)
    """Live (unexpired) personal MCP tokens one user may hold, per organization when there are any (1-1000)."""
    invitation_lifetime: int = Field(default=604_800, ge=3600, le=2_592_000)
    """Seconds an invitation stays valid (`INVITATION_LIFETIME`; seven days, from an hour to 30 days), counted from
    when its mail is handed over or sent (`INVITATION_EXPIRY_STARTS`). A resend restarts it."""
    invitation_expiry_starts: Literal["queued", "sent"] = "queued"
    """When an invitation's lifetime starts (`INVITATION_EXPIRY_STARTS`): `queued`, when its mail is handed over
    (for an invitation that is not held, when it is created); `sent`, when the provider accepted the mail (its
    receipt), and until then it has no expiry and cannot be accepted."""
    invitation_resend_cooldown: int = Field(default=60, ge=0)
    """Seconds after a delivery before `ResendInvitation` may deliver the invitation again (`INVITATION_RESEND_COOLDOWN`)."""
    invitation_mails_per_address_per_day: int = Field(default=5, ge=0)
    """The most invitation mails one organization may send to one address in a rolling 24 hours
    (`INVITATION_MAILS_PER_ADDRESS_PER_DAY`), counted per delivery (invite, resend, release) in the rate-limit store;
    0 for none. Needs `rate_limits`: without it the cap is skipped, with a warning at start-up."""
    invitation_mails_per_organization_per_day: int = Field(default=0, ge=0)
    """The most invitation mails one organization may send in a rolling 24 hours
    (`INVITATION_MAILS_PER_ORGANIZATION_PER_DAY`); 0 (the default) for none. Needs `rate_limits`."""
    invitation_receipt_timeout: int | None = Field(default=None, ge=60)
    """Seconds after a delivery that an invitation whose mail receipt has not come back reads as failed (`stale`) in
    `ListInvitations` (`INVITATION_RECEIPT_TIMEOUT`). Unset: `MAIL_JOB_MAX_AGE` plus 600 with the `jobs` feature (a
    queued mail may still be sent until then), an hour without."""
    organization_header: str = "X-Organization"
    organization_refusal: Literal["forbidden", "not_found"] = "forbidden"
    """How a caller naming an organization in the organization header that is not theirs is refused
    (`ORGANIZATION_REFUSAL`): `forbidden`, 403 "You are not a member of this organization" (an unknown
    organization answers the same); `not_found`, 404 "Organization not found" for an unknown organization, a
    non-member and an API key of another organization alike (the code is `organization_not_found`). An
    organization named by an action argument (`Action.organization_argument`) is always refused so."""
    organization_owners: Literal["one", "many"] = "many"
    """How many owners an organization may have (`ORGANIZATION_OWNERS`, read with the `organizations` feature):
    `many`, the default, any number (an owner may invite or grant `owner`); `one`, at most one, which the database
    itself keeps with a unique index on memberships (`uq_memberships_one_owner`, written by `panther migration:create`)
    and Bast's actions refuse first (`owner_taken`). It shapes the schema: change it, then make a migration."""
    error_codes: Annotated[dict[str, str], AfterValidator(_error_codes)] = Field(default_factory=dict)
    """The code each door shows for a Bast error (`ERROR_CODES`, a JSON object): `{"forbidden": "FORBIDDEN"}`
    answers `FORBIDDEN` wherever Bast would answer `forbidden`. Keys are Bast's own codes
    (`bast.errors.BAST_ERROR_CODES`; an unknown one is refused); a code of the app's own is never renamed. Unset,
    every code is Bast's."""
    max_page_size: int = 100
    default_page_size: int = 25
    delete_mode: Literal["soft", "hard"] = DEFAULT_DELETE_MODE
    """What a plain `.delete()` does to a `bast.SoftDelete` model (the built-in `User`, `Organization` and
    `Membership` included), and so every door's generated delete (`DELETE_MODE`; unset, `DEFAULT_DELETE_MODE`):
    `hard`, the default, it removes the row, so existing apps keep today's behaviour; `soft`, it marks the row
    deleted, and every scoped read hides it.
    `soft_delete()`, `restore()` and `force_delete()` do what they say under either. A model without the mixin
    is always hard-deleted, whatever this says. Read when `.delete()` runs."""
    mail_mailer: str = "console"
    """The default mailer: a mailer named in `config/mail.py`, or (without that file) one of console,
    memory, smtp, mailgun, resend, ses, configured by the settings below."""
    mail_host: str | None = None
    mail_port: int = 587
    mail_username: str | None = None
    mail_password: SecretStr | None = None
    mail_from_address: str | None = None
    mailgun_domain: str | None = None
    mailgun_secret: SecretStr | None = None
    mailgun_endpoint: str = "https://api.mailgun.net"
    resend_key: SecretStr | None = None
    ses_key: str | None = None
    ses_secret: SecretStr | None = None
    ses_region: str | None = None
    ses_profile: str | None = None
    """The `~/.aws` profile SES takes credentials from when `ses_key`/`ses_secret` are not set (else AWS's default chain)."""
    queue_driver: Literal["redis", "memory"] = "redis"
    """Where the `jobs` feature queues work: Redis (the default) or in this process (tests, scripts)."""
    redis_url: Annotated[SecretStr | None, AfterValidator(_redis_url)] = None
    """The Redis server the features that use Redis connect to (`REDIS_URL`): `redis://`, `rediss://` or `unix://`.
    Read as redis-py reads it when the settings are built, so a URL it cannot read is refused at start-up."""
    job_status_retention: int = 604_800
    """Seconds a finished job's status is kept (seven days)."""
    job_visibility_margin: int = Field(default=30, ge=20)
    """Seconds added to a job's time limit before an unacknowledged job is delivered again. At least 20: a
    job past its limit may still run follow-ups for 5 s (`bast.pipeline.FOLLOW_UP_FLOOR`), wait 5 s for the last one's
    commit (`bast.database.session.COMMIT_GRACE`; or, on SQL Server, for its cancelled statement to stop,
    `bast.database.odbc.STOP_GRACE`) and 5 s for its audit entry and event handlers
    (`bast._context.AFTER_COMMIT_GRACE`). The other 5 are for its own audit entry, for settling it and for clocks that
    differ. Handlers have no limit when nobody cancels: jobs with slow ones need more."""
    mail_job_max_age: int = Field(default=86_400, ge=3600)
    """Seconds after it was queued that a mail job (`mail` with `jobs`) may still be sent: one that is older
    when a worker takes it (a long outage, an operator's late retry, or a captured job queued again by
    someone with write access to Redis) is parked as "MailExpired" instead. A day by default, which is
    also how long Resend keeps an idempotency key. At least an hour: a mail's retries take about 15 minutes."""
    job_payload_max_bytes: int = Field(default=1_048_576, ge=1024)
    """Largest a job's inputs may be, encoded as compact UTF-8 JSON (one mebibyte). Larger is refused when
    the job is queued (ConfigurationError): the queue stores them whole."""
    graphql_max_depth: int = 10
    """Deepest GraphQL selection nesting accepted; deeper queries are refused before execution."""
    graphql_max_root_fields: int = 20
    """Most root fields (aliases and fragments included) in one GraphQL operation; refused before execution."""
    graphql_max_document_bytes: int = Field(default=65536, ge=1)
    """The largest GraphQL document (the `query` string, in UTF-8 bytes) one HTTP request may carry
    (`GRAPHQL_MAX_DOCUMENT_BYTES`, 64 KiB): a larger one is answered `bad_request` before it is parsed, which runs
    on the event loop and reads comments and strings, not just tokens. WebSocket subscribes have their own cap,
    `graphql_max_subscription_document_bytes`. Variables travel beside the document and are not counted."""
    graphql_max_document_lines: int = Field(default=5000, ge=1)
    """Most lines in one GraphQL document (`GRAPHQL_MAX_DOCUMENT_LINES`), on HTTP and in a WebSocket `subscribe`: one
    of more is answered `bad_request` before it is parsed. graphql-core reads a block string a line at a time on the
    event loop, so line breaks cost more than text of the same size. `\\n`, `\\r` and `\\r\\n` each end a line, wherever
    they are. It follows the cap on bytes; a value above that cap refuses nothing more."""
    graphql_max_tokens: int = Field(default=1000, ge=1)
    """Most tokens (names, punctuation, values, comments) in one GraphQL document (`GRAPHQL_MAX_TOKENS`): the
    parser stops at the first one over and the request is answered `bad_request`. A string or a comment is one
    token however long; commas and whitespace are none."""
    graphql_max_selections: int = Field(default=600, ge=1)
    """Most selections (fields, fragment spreads, inline fragments) in one GraphQL document once its fragments are
    expanded (`GRAPHQL_MAX_SELECTIONS`): every operation and fragment definition, a fragment counted again wherever
    it is spread, and each definition counting four more. Over it, the document is answered `bad_request` before
    it is validated (`bast._graphql_shape`)."""
    graphql_max_overlaps: int = Field(default=1000, ge=0)
    """Most pairs of overlapping selections in one GraphQL document (`GRAPHQL_MAX_OVERLAPS`): two fields with one
    response name, two fragment spreads, or a field and a fragment spread, at one place in the response once
    fragments are expanded, which validation compares pair by pair. Over it, the document is answered `bad_request`
    before it is validated."""
    graphql_max_relation_loads: int = 2000
    """Most relation fields one GraphQL request may load; further ones fail with `bad_request`."""
    graphql_max_connections: int = Field(default=1, ge=1)
    """Most database connections one GraphQL request holds at once (`GRAPHQL_MAX_CONNECTIONS`): root fields
    and relation loads past it wait their turn inside the request. At most `database_pool_size` +
    `database_max_overflow` (refused above it). Keep it below the pool: equal to it, one request can still
    hold every connection."""
    graphql_max_subscriptions: int = Field(default=20, ge=1)
    """Most GraphQL subscriptions one connection may have active at once (`GRAPHQL_MAX_SUBSCRIPTIONS`); a
    further one is refused with `bad_request`."""
    graphql_max_subscription_document_bytes: int = Field(default=8192, ge=1)
    """The largest GraphQL document (the `query` string, in UTF-8 bytes) a WebSocket `subscribe` may carry
    (`GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES`, 8 KiB): a larger one is answered `error` with `bad_request` before it is
    parsed or validated, both of which run on the event loop. The shape bounds (`graphql_max_tokens`,
    `graphql_max_selections`, `graphql_max_overlaps`) apply within it, as on HTTP."""
    graphql_ide: Annotated[bool | None, BeforeValidator(_empty_is_unset)] = None
    """Serve GraphiQL at GET /graphql; unset (or empty), it follows `debug`. Read `graphql_ide_enabled`, the
    effective value, rather than this field. Introspection is always on."""
    app_url: str = DEFAULT_APP_URL
    """Where the app is reached: local disks' download and upload links point here. An absolute
    http(s) URL with a host and no query or fragment (checked at startup by the storage feature)."""
    oauth_connections_max_per_user: int = Field(default=25, ge=1, le=1000)
    """Live OAuth connections one user may hold, per organization when there are any (1-1000)."""
    oauth_consent_url: str | None = None
    """Where the `oauth` feature sends a person to approve an MCP client: your front end's consent page. https, or
    http to this machine (checked at startup); the page gets the request's id in its query."""
    storage_disk: str = "local"
    """The default disk: a disk named in `config/storage.py`, or (without that file) `local` or `spaces`."""
    storage_root: str = "storage"
    """The `local` disk's directory (without `config/storage.py`), relative to the working directory at startup."""
    spaces_key: str | None = None
    """The DigitalOcean Spaces access key (with STORAGE_DISK=spaces and no `config/storage.py`)."""
    spaces_secret: SecretStr | None = None
    spaces_region: str | None = None
    """The Spaces region, such as nyc3; the endpoint is `https://<region>.digitaloceanspaces.com` unless SPACES_ENDPOINT says otherwise."""
    spaces_bucket: str | None = None
    spaces_endpoint: str | None = None
    spaces_path_style: bool = False
    """Put the bucket in the URL path (`SPACES_ENDPOINT` pointing at MinIO without MINIO_DOMAIN) rather than the host name."""
    spaces_public_endpoint: Annotated[str | None, BeforeValidator(_empty_is_unset)] = None
    """Where presigned links point, when a browser reaches the storage server differently from the app
    (`http://localhost:8333` for a server the app reaches as `http://s3:8333`). Unset (or empty), links use `SPACES_ENDPOINT`."""
    storage_allow_http_endpoint: bool = False
    """Accept plain-http S3 endpoints to hosts other than this machine, for a storage server in a local
    Compose network. Honoured only with `DEBUG=true`: set without it, startup refuses (credentials would travel in the clear)."""
    upload_max_bytes: int = 10 * 1024 * 1024
    """The largest file an upload may be (10 MB)."""
    request_max_bytes: int = 1024 * 1024
    """The largest request body on any route but an upload route (1 MiB): over it is 413 `too_large`,
    refused on its `Content-Length` before a byte is read, or the moment a streamed body passes it.
    Checked at startup to be above zero (see `bast.body_limit`)."""
    request_max_json_depth: int = Field(default=64, ge=1, le=200)
    """The deepest JSON any door accepts (64 levels of arrays and objects, counted from the body's or
    message's root; 1 to 200): a REST JSON body or multipart field, a GraphQL HTTP body, a `/realtime` or
    `/graphql` WebSocket message, an `/mcp` body. The cap is on the whole text, not on a field: a GraphQL
    variable's value has two levels fewer over HTTP (`{"variables": {"v": …}}`). Deeper is refused as
    malformed input before it is decoded (see `bast.json_depth`)."""
    request_upload_max_bytes: int = 10 * 1024 * 1024
    """The largest multipart request body on a REST route whose action takes an `Upload` (a JSON body there keeps `REQUEST_MAX_BYTES`),
    and the largest multipart GraphQL request (10 MB); checked at startup to be above zero and at least
    `REQUEST_MAX_BYTES`."""
    upload_reference_lifetime: int = 24 * 60 * 60
    """Seconds an upload reference stays valid (24 h), from 60 to 604800 (7 days); never shorter than its link's own lifetime."""
    cors_allowed_origins: CommaList = []
    """Origins whose pages may read responses (`CORS_ALLOWED_ORIGINS`); empty: CORS is off. Rules: `bast.cors`."""
    cors_allowed_methods: CommaList = ["GET", "POST", "PUT", "PATCH", "DELETE"]
    """Methods a preflight may ask for."""
    cors_allowed_headers: CommaList = ["Authorization", "Content-Type"]
    """Request headers a preflight may ask for; the organization header is always allowed too."""
    cors_exposed_headers: CommaList = ["Retry-After"]
    """Response headers a page may read."""
    cors_max_age: int = Field(default=600, ge=0)
    """Seconds a browser may cache a preflight answer."""
    csrf_protection: bool = True
    """Refuse state-changing requests a browser marks cross-site (`CSRF_PROTECTION`); false: no guard. Rules:
    `bast.csrf`."""
    csrf_trusted_origins: CommaList = []
    """Extra origins whose pages may send state-changing requests without credentials (`CSRF_TRUSTED_ORIGINS`),
    in `CORS_ALLOWED_ORIGINS`'s syntax; a lone `*` is refused (set `CSRF_PROTECTION=false` instead)."""

    trusted_proxies: Annotated[str, AfterValidator(_trusted_proxies)] = ""
    """Reverse proxies whose `X-Forwarded-For` or `Forwarded` (per `TRUSTED_PROXY_HEADER`) is believed
    (`TRUSTED_PROXIES`): comma-separated addresses or CIDR ranges. Empty: the socket peer is the client. Read
    through `bast._client.ClientAddresses`."""
    trusted_proxy_header: Annotated[ProxyHeader, BeforeValidator(_lower_case)] = "x-forwarded-for"
    """The one header the trusted proxies write the client's address in (`TRUSTED_PROXY_HEADER`):
    `x-forwarded-for` or `forwarded` (RFC 7239), in any case. Only that header is read, the other is ignored: a proxy that
    writes one passes a client's own copy of the other through untouched, so reading both would believe it."""

    views_templates_dir: str = "templates"
    """The app's templates (`VIEWS_TEMPLATES_DIR`, the `views` feature), relative to the working directory at startup."""
    views_static_dir: str = "static"
    """The app's static files (`VIEWS_STATIC_DIR`), relative to the working directory at startup; served at `STATIC_URL`."""
    static_url: str = "/static"
    """The path static files are served under (`STATIC_URL`): starts with `/`, no trailing `/`."""
    views_csp: str = DEFAULT_CSP
    """The `Content-Security-Policy` of every page (`VIEWS_CSP`); it must contain a `frame-ancestors` directive."""
    views_form_max_bytes: int = Field(default=1_000_000, ge=1)
    """The largest form body a page route takes (`VIEWS_FORM_MAX_BYTES`); larger is refused with 413."""
    session_store: Literal["database", "redis"] = "database"
    """Where cookie sign-in sessions are kept (`SESSION_STORE`): the database, or Redis (`REDIS_URL`)."""
    session_idle_timeout: int = Field(default=1800, ge=60)
    """Seconds a signed-in browser session may go unused before it ends (`SESSION_IDLE_TIMEOUT`, 30 minutes)."""
    session_absolute_timeout: int = Field(default=28800, ge=60)
    """Seconds after sign-in a browser session ends however it is used (`SESSION_ABSOLUTE_TIMEOUT`, 8 hours)."""
    sign_in_path: str = "/sign-in"
    """Where an anonymous visitor is sent when a page's action needs a signed-in user (`SIGN_IN_PATH`)."""

    rate_limit_store: Literal["redis", "memory"] = "redis"
    """Where the `rate_limits` feature keeps its counters (`RATE_LIMIT_STORE`): Redis (`REDIS_URL`), shared by every
    process, or memory, which counts per process (one worker, tests, development)."""
    rate_limit_fail: Literal["open", "closed"] = "open"
    """What a limit does when the store cannot be reached (`RATE_LIMIT_FAIL`): let the call through (open) or refuse it
    (closed). A limit that sets its own `fail` keeps it; the built-in auth limits fail closed."""

    realtime_broker: Literal["redis", "memory"] = "redis"
    """How the `realtime` feature fans a publication out (`REALTIME_BROKER`): Redis pub/sub (`REDIS_URL`), reaching
    every process, or memory, which reaches only this process's connections (one worker, tests, development)."""
    realtime_redis_channel: str = Field(default="bast:realtime", min_length=1)
    """The Redis pub/sub channel the `realtime` feature publishes on (`REALTIME_REDIS_CHANNEL`); apps sharing one
    Redis need different ones."""
    realtime_auth_timeout: float = Field(default=5, gt=0, allow_inf_nan=False)
    """Seconds a new WebSocket connection has to send its `auth` message (`REALTIME_AUTH_TIMEOUT`); then closed 4408."""
    realtime_idle_timeout: float = Field(default=60, gt=0, allow_inf_nan=False)
    """Seconds a connection may stay silent (no message, not even a `ping`) before it is closed 4408
    (`REALTIME_IDLE_TIMEOUT`)."""
    realtime_max_message_bytes: int = Field(default=65536, ge=1)
    """The largest message a client may send (`REALTIME_MAX_MESSAGE_BYTES`); a larger one closes the connection 1009."""
    realtime_max_connections_per_user: int = Field(default=10, ge=1)
    """Open connections one actor may hold in one process (`REALTIME_MAX_CONNECTIONS_PER_USER`); anonymous
    connections count per client address. One more is closed 4429."""
    realtime_max_pending_per_address: int = Field(default=10, ge=1)
    """Connections one client address (an IPv6 one by its /64) may hold open before they authenticate
    (`REALTIME_MAX_PENDING_PER_ADDRESS`); one more is refused at the handshake (429)."""
    realtime_max_pending: int = Field(default=1000, ge=1)
    """Connections one process holds open before they authenticate, from every address together
    (`REALTIME_MAX_PENDING`); one more is refused at the handshake (429)."""
    realtime_max_subscriptions: int = Field(default=100, ge=1)
    """Channels one connection may subscribe to at once (`REALTIME_MAX_SUBSCRIPTIONS`)."""
    realtime_send_queue: int = Field(default=256, ge=1)
    """Messages waiting to be written to one connection (`REALTIME_SEND_QUEUE`); a client too slow to keep the
    queue below this is closed 1013, never buffered without limit."""
    realtime_recheck_interval: float = Field(default=30, gt=0, allow_inf_nan=False)
    """Seconds between two checks of a connection's credential and membership (`REALTIME_RECHECK_INTERVAL`): the
    longest a revocation Bast is not told about directly takes to close the connection."""
    cache_store: str = "redis"
    """The default cache store (`CACHE_STORE`, the `cache` feature): a store named in `config/cache.py`, or (without
    that file) `redis` (`REDIS_URL`), shared by every process, or `memory`, one process's own (tests, development)."""
    search_backend: str = "database"
    """Where the `search` feature finds records (`SEARCH_BACKEND`): `database` (the app's database's own full-text
    search), `memory` (one process's own: tests, development), or a backend a package installs. Wins over `backend`
    in `config/search.py`; an unknown name is refused at startup, naming the installed ones."""
    cache_prefix: str = "bast:cache:"
    """The prefix of every key the Redis cache store writes (`CACHE_PREFIX`); a store in `config/cache.py` gets
    this plus its name unless it sets its own `prefix`."""
    cache_max_value_bytes: int = Field(default=1024 * 1024, ge=1)
    """The largest value the cache stores, encoded (`CACHE_MAX_VALUE_BYTES`, 1 MiB): a larger one is not cached."""
    cache_timeout: float = Field(default=0.25, gt=0, allow_inf_nan=False)
    """Seconds a Redis cache call may take before it counts as a miss (`CACHE_TIMEOUT`)."""
    cache_lock_timeout: float = Field(default=10, gt=0, allow_inf_nan=False)
    """Seconds other processes wait for one computing a missing `remember` value before computing it themselves
    (`CACHE_LOCK_TIMEOUT`)."""
    cache_memory_max_entries: int = Field(default=10_000, ge=1)
    """The most entries the memory cache store keeps (`CACHE_MEMORY_MAX_ENTRIES`); past it the least recently used go."""
    ai_model: Annotated[str | None, BeforeValidator(_empty_is_unset)] = None
    """The default named model (`AI_MODEL`, the `ai` feature): a model named in `config/ai.py`; unset, the one named
    `default`."""
    ai_usage_limit: Annotated[Decimal | None, BeforeValidator(_empty_is_unset), AfterValidator(_usage_limit)] = None
    """The most an organization may spend on AI in a calendar month (`AI_USAGE_LIMIT`, in the app's own currency);
    `0` or unset means no limit."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """pydantic-settings' sources in its order, except that a blank value (empty, or only whitespace) means the
        setting's default: it is left out of the environment and `.env`, and a blank real variable also hides
        `.env`'s value, as any real variable does (a stray `.env` in a container never fills a blank production
        variable). Values given in code are not the environment and are kept."""
        blank: set[str] = set()
        if isinstance(env_settings, EnvSettingsSource):
            blank = {name for name, value in env_settings.env_vars.items() if _is_blank(value)}
            env_settings.env_vars = {name: value for name, value in env_settings.env_vars.items() if name not in blank}
        if isinstance(dotenv_settings, EnvSettingsSource):  # the dotenv source is an EnvSettingsSource too
            dotenv_settings.env_vars = {
                name: value
                for name, value in dotenv_settings.env_vars.items()
                if name not in blank and not _is_blank(value)
            }
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    @field_validator("storage_allow_http_endpoint")
    @classmethod
    def _http_endpoint_only_in_debug(cls, value: bool, info: ValidationInfo) -> bool:
        # A field error, not a model one: it names this setting, and its input is this value alone (a
        # model-level error would quote the start of every setting, APP_KEY first). `debug` is declared
        # above, so it is read already; when it is itself invalid, its own error is reported instead.
        if value and info.data.get("debug") is False:
            raise _Refused(
                "STORAGE_ALLOW_HTTP_ENDPOINT=true is only for development: set DEBUG=true as well, or remove "
                "STORAGE_ALLOW_HTTP_ENDPOINT (production S3 endpoints must be https)"
            )
        return value

    @model_validator(mode="after")
    def _graphql_connections_within_pool(self) -> Self:
        pool = self.database_pool_size + self.database_max_overflow
        if self.graphql_max_connections > pool:
            raise _Refused(
                "GRAPHQL_MAX_CONNECTIONS is more than the pool holds (DATABASE_POOL_SIZE + DATABASE_MAX_OVERFLOW): "
                "one GraphQL request could want more connections than the pool has"
            )
        return self

    @property
    def graphql_ide_enabled(self) -> bool:
        """Whether GraphiQL is served at GET /graphql: `graphql_ide` when set, otherwise `debug`."""
        return self.debug if self.graphql_ide is None else self.graphql_ide


def env(name: str) -> SecretStr | None:
    """The variable `name` from the environment, else from the app's `.env` (the working directory's), as a
    `SecretStr`; `None` when it is unset. A blank value (empty, or only whitespace) counts as unset, as it does for
    every setting, and a blank real variable hides `.env`'s value. For `config/ai.py` keys: Bast's settings ignore
    names they do not declare, and `os.environ` alone misses `.env`. A `.env` that is not UTF-8 is a
    `ConfigurationError` that withholds its content."""
    value = os.environ.get(name)
    if value is None:
        unreadable = False
        try:
            value = dotenv_values(".env", encoding="utf-8").get(name)
        except UnicodeDecodeError:  # its `object` and repr hold the whole file
            unreadable = True
        if unreadable:  # raised outside the `except`: nothing holding the file is chained to it
            raise ConfigurationError(f"Invalid settings (values withheld): {_UNREADABLE_DOTENV}")
    return None if value is None or _is_blank(value) else SecretStr(value)


_settings: Settings | None = None


def configure_settings(s: Settings) -> None:
    global _settings
    _settings = s


def get_settings() -> Settings:
    """Return the configured settings, lazily reading the environment on first use."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings
