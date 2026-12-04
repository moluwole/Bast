"""The `mail` feature: named mailers (built and checked at startup), and mail sent after the action that queued it commits."""

from typing import TYPE_CHECKING, Final, override

from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class MailModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.config import load_mail_config
        from bast.mail import register_handler
        from bast.mail.mailers import build_mailers

        # As the schedule does: read `config/mail.py` from the app's config package; features given in
        # code without one read none (no file is imported from the working directory).
        package = app.config_package
        config = load_mail_config(package) if package is not None else None
        mailers = build_mailers(app.settings, config)  # a bad mailer stops startup here
        hooks.mail = mailers
        hooks.shutdown = (*hooks.shutdown, mailers.close)
        register_handler()


MODULE: Final = MailModule(name="mail", imports=("bast.mail",), imports_with=(("jobs", "bast.mail.job"),))
