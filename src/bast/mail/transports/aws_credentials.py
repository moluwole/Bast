"""AWS credentials from the standard chain (environment variables, `~/.aws` profiles, EC2/ECS/Lambda
roles, IRSA, SSO), through aiobotocore's async resolver (install `bast[ses]`). Only the credential
source is AWS's; requests are still signed by Bast's own Signature V4.

`aiobotocore` is imported when credentials are first resolved, never at import time, so `bast.mail`
and the other transports work without it.

Caching: the resolved credentials object is kept (one per event loop, as a refreshable provider's
HTTP clients belong to the loop that created them) and asked for its frozen key, secret and token on
every send. Static credentials answer instantly; refreshable ones (roles, SSO) re-read only when near
expiry, so a long-running process always signs with current credentials.

Startup: `check_at_startup` resolves once from a worker thread (so it works with or without a running
loop) and gives up after `STARTUP_TIMEOUT` seconds, so an instance-metadata lookup that stalls off AWS
cannot hang startup. botocore's own metadata timeout is one second with one attempt; this is the outer
bound for the whole chain, SSO and role calls included.

Nothing here puts a key, secret or token in an error: errors name the profile (a name, not a secret)
or the exception class."""

from __future__ import annotations

import asyncio
import threading
from types import ModuleType
from typing import Any, NamedTuple

from bast.errors import ConfigurationError

STARTUP_TIMEOUT = 10.0
"""Seconds the startup check waits for the whole credential chain."""

NONE_FOUND = (
    "the ses mail transport found no AWS credentials: set SES_KEY and SES_SECRET, or give it an AWS "
    "profile (SES_PROFILE, or AWS_PROFILE) or a role (environment variables, ~/.aws, an EC2/ECS/Lambda "
    "role, IRSA or SSO)"
)


class Resolved(NamedTuple):
    key: str
    secret: str
    token: str | None


class NoCredentials(Exception):
    """The chain found nothing."""


class CredentialsFailed(Exception):
    """The chain raised: the message is the exception class only."""


def require_aiobotocore() -> ModuleType:
    try:
        import aiobotocore.session  # type: ignore[reportMissingTypeStubs]
    except ImportError:
        raise ConfigurationError(
            "the ses transport needs aiobotocore to read AWS credentials from the environment, a profile "
            "or a role: pip install 'bast[ses]' (or set SES_KEY and SES_SECRET)"
        ) from None
    return aiobotocore.session


async def _credentials(profile: str | None) -> Any:
    session: Any = require_aiobotocore().get_session()
    if profile:
        session.set_config_variable("profile", profile)
    return await session.get_credentials()


async def _freeze(credentials: Any) -> Resolved:
    frozen: Any = credentials.get_frozen_credentials()
    if asyncio.iscoroutine(frozen):  # aiobotocore's are coroutines; botocore's plain ones are not
        frozen = await frozen
    token: Any = frozen.token
    return Resolved(str(frozen.access_key), str(frozen.secret_key), str(token) if token else None)


class ChainCredentials:
    def __init__(self, profile: str | None = None) -> None:
        self.profile = profile
        self._loop: asyncio.AbstractEventLoop | None = None
        self._credentials: Any = None

    async def current(self) -> Resolved:
        """The key, secret and token to sign with now; raises `NoCredentials` or `CredentialsFailed`."""
        loop = asyncio.get_running_loop()
        try:
            if self._credentials is None or self._loop is not loop:
                credentials = await _credentials(self.profile)
                if credentials is None:
                    raise NoCredentials
                self._credentials, self._loop = credentials, loop
            return await _freeze(self._credentials)
        except (NoCredentials, ConfigurationError):
            raise
        except Exception as error:
            kind = type(error).__name__
        # raised outside the `except`, so the exception has no __context__ (it may quote credentials)
        raise CredentialsFailed(kind)

    def check_at_startup(self) -> None:
        """Resolve once now or raise `ConfigurationError` naming what is missing."""

        outcome: list[BaseException | None] = []
        done = threading.Event()

        def run() -> None:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(
                    asyncio.wait_for(ChainCredentials(self.profile).current(), STARTUP_TIMEOUT)
                )
                outcome.append(None)
            except BaseException as error:
                outcome.append(error)
            finally:
                loop.close()  # no shutdown_default_executor: a stuck lookup thread must not hold startup
                done.set()

        # A daemon thread, abandoned if it outlives the bound (asyncio.run would wait for its executor).
        threading.Thread(target=run, name="bast-ses-credentials", daemon=True).start()
        try:
            if not done.wait(STARTUP_TIMEOUT + 1.0):
                raise TimeoutError
            if outcome[0] is not None:
                raise outcome[0]
        except NoCredentials:
            raise ConfigurationError(NONE_FOUND) from None
        except TimeoutError:
            raise ConfigurationError(
                f"resolving AWS credentials for the ses mail transport did not finish within "
                f"{STARTUP_TIMEOUT:g} seconds: set SES_KEY and SES_SECRET, or fix the AWS profile or role"
            ) from None
        except CredentialsFailed as error:
            if str(error) == "ProfileNotFound" and self.profile:
                raise ConfigurationError(
                    f"the ses mail transport's AWS profile {self.profile!r} does not exist"
                ) from None
            raise ConfigurationError(
                f"the ses mail transport could not resolve AWS credentials ({error}): check the AWS profile, "
                "role or SSO session, or set SES_KEY and SES_SECRET"
            ) from None
