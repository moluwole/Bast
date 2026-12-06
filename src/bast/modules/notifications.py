"""The `notifications` feature: in-app notifications for users, and the mail channel through `bast.mail`."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class NotificationsModule(Module):
    """Refuses, at startup, a notification class that sends mail while the `mail` feature is off."""

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.notifications.notification import notification_classes

        if "mail" in hooks.features:
            return
        for cls in sorted(notification_classes(), key=lambda cls: (cls.__module__, cls.__qualname__)):
            if "mail" in cls.channels:
                raise ConfigurationError(
                    f"{cls.__name__} sends mail but the 'mail' feature is off: add 'mail' to features in config/app.py"
                )


MODULE: Final = NotificationsModule(name="notifications", requires=("database", "auth"), imports=("bast.notifications",))
