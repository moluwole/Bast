"""The `notifications` feature: in-app notifications for users, and the mail channel through `bast.mail`."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class NotificationsModule(Module):
    """Refuses, at startup, a notification class of the app that sends mail while the `mail` feature is off.

    "Of the app" means defined in one of the app's `modules` or a submodule of one: a class defined anywhere
    else in the process (another app's, a test's) is not this app's to answer for."""

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.notifications.notification import notification_classes

        if "mail" in hooks.features:
            return
        owned = app.modules
        for cls in sorted(notification_classes(), key=lambda cls: (cls.__module__, cls.__qualname__)):
            if "mail" in cls.channels and any(cls.__module__ == name or cls.__module__.startswith(f"{name}.") for name in owned):
                raise ConfigurationError(
                    f"{cls.__name__} sends mail but the 'mail' feature is off: add 'mail' to features in config/app.py"
                )


MODULE: Final = NotificationsModule(name="notifications", requires=("database", "auth"), imports=("bast.notifications",))
