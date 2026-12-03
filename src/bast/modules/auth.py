"""The `auth` feature: accounts, tokens, API keys, and resolving who a request is from."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast

MIN_APP_KEY_BYTES: Final = 32


class AuthModule(Module):
    @override
    def check(self, settings: Settings) -> None:
        if settings.app_key is None:
            raise ConfigurationError("APP_KEY is not set: it signs access tokens (set it in the environment or .env)")
        if len(settings.app_key.get_secret_value().encode()) < MIN_APP_KEY_BYTES:
            raise ConfigurationError(f"APP_KEY must be at least {MIN_APP_KEY_BYTES} bytes long")

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.auth.request import RequestCallerStep

        # Resolves credentials and the organization header in one step until the two are split.
        hooks.callers = (*hooks.callers, RequestCallerStep(app.settings))


MODULE: Final = AuthModule(
    name="auth",
    requires=("database",),
    packages=(("jwt", "auth"), ("argon2", "auth")),
    imports=("bast.auth",),
)
