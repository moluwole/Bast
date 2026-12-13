"""The `mail` feature: named mailers (built and checked at startup), and mail sent after the action that queued it commits."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class MailModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.config import load_mail_config
        from bast.mail.sending import flush_on_shutdown, register_handler
        from bast.mail.mailers import build_mailers

        # As the schedule does: read `config/mail.py` from the app's config package; features given in
        # code without one read none (no file is imported from the working directory).
        if "jobs" in hooks.features:
            _check_app_key(app)
            try:  # queued mail is encrypted with it (bast.mail.sealed)
                import cryptography.hazmat.primitives.ciphers.aead  # noqa: F401  # pyright: ignore[reportUnusedImport]
            except ImportError:
                raise ConfigurationError("'mail' with 'jobs' needs: pip install 'Bast[jobs]' (it encrypts queued mail with cryptography)") from None
        package = app.config_package
        config = load_mail_config(package) if package is not None else None
        mailers = build_mailers(app.settings, config)  # a bad mailer stops startup here
        hooks.mail = mailers
        # Shutdown callbacks run last registered first: mail still being delivered is waited for, then closed.
        hooks.shutdown = (*hooks.shutdown, mailers.close, flush_on_shutdown)
        register_handler()


def _check_app_key(app: "Bast") -> None:
    """Mail queued as jobs is signed and encrypted with keys from APP_KEY: without one, anyone who can
    write to the queue could send any mail as the app, and anyone who can read it could read the mail."""
    from bast.modules.auth import MIN_APP_KEY_BYTES

    key = app.settings.app_key
    if key is None or not key.get_secret_value():
        raise ConfigurationError(
            "'mail' with 'jobs' needs APP_KEY: queued mail is signed and encrypted with it "
            "(run `panther generate:key`, or set it in the environment or .env)"
        )
    if len(key.get_secret_value().encode()) < MIN_APP_KEY_BYTES:
        raise ConfigurationError(
            f"'mail' with 'jobs' needs an APP_KEY of at least {MIN_APP_KEY_BYTES} bytes "
            "(run `panther generate:key` for a new one)"
        )


MODULE: Final = MailModule(name="mail", imports=("bast.mail",), imports_with=(("jobs", "bast.mail.job"),))
