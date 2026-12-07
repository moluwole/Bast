"""An app module with a notification that sends mail (tests/notifications/test_module.py)."""

from bast.notifications import InAppContent, MailContent, Notification


class InvoicePaid(Notification):
    channels = ("mail", "in_app")

    def to_mail(self, user: object) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
        return MailContent(subject="s", text="t")

    def to_in_app(self, user: object) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
        return InAppContent(title="t")
