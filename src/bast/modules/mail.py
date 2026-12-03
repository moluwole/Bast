"""The `mail` feature: outgoing mail, sent after the action that queued it commits."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast


class MailModule(Module):
    @override
    def check(self, settings: Settings) -> None:
        if settings.mail_mailer == "smtp" and (not settings.mail_host or not settings.mail_from_address):
            raise ConfigurationError(
                "MAIL_MAILER=smtp needs MAIL_HOST and MAIL_FROM_ADDRESS (set them in the environment or .env)"
            )

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.mail import register_handler

        register_handler()


MODULE: Final = MailModule(name="mail", imports=("bast.mail",))
