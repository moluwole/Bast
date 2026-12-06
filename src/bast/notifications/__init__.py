"""Notifications (the `notifications` feature): tell users that something happened, by mail and in the app.

A notification is a class naming its channels and what each one says::

    from bast.notifications import InAppContent, MailContent, Notification

    class InvoicePaid(Notification):
        channels = ("mail", "in_app")

        def __init__(self, invoice: Invoice) -> None:
            self.invoice = invoice

        def to_mail(self, user: User) -> MailContent:
            return MailContent(subject=f"Invoice {self.invoice.number} paid", text="Thank you.")

        def to_in_app(self, user: User) -> InAppContent:
            return InAppContent(title="Invoice paid", data={"invoice_id": self.invoice.id})

`to_mail` and `to_in_app` may be `async`. A class is checked when it is defined: its channels, its kind
and that it writes what each channel needs. The in-app copy is stored as an `InAppNotification` row
(`bast.notifications.models`), a global model carrying the organization it was sent in.

With the feature on, a notification that lists `mail` while the `mail` feature is off stops startup.
"""

from bast.notifications import models as models
from bast.notifications.notification import (
    Channel,
    InAppContent,
    MailContent,
    Notification,
    notification_classes,
)

__all__ = ["Channel", "InAppContent", "MailContent", "Notification", "notification_classes"]
