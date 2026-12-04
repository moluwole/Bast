"""Build the RFC 5322 message for a `Message`; shared by the transports that send raw mail
(SMTP, SES). Nothing here is specific to one transport."""

from email.message import EmailMessage

from bast.mail.message import Message

_DEFAULT_TYPE = ("application", "octet-stream")


def _content_type(value: str) -> tuple[str, str]:
    maintype, slash, subtype = value.split(";", 1)[0].strip().partition("/")
    if not slash or not maintype or not subtype:
        return _DEFAULT_TYPE
    return maintype, subtype


def build_mime(message: Message, *, sender: str) -> EmailMessage:
    """The MIME message for `message` sent from `sender`.

    `From` is `sender` (the resolved address, not `message.sender`). Bcc recipients get no header
    and tags are not written: both belong to the envelope or the provider, not the message."""
    mime = EmailMessage()
    mime["From"] = sender
    mime["To"] = ", ".join(message.to)
    if message.cc:
        mime["Cc"] = ", ".join(message.cc)
    if message.reply_to:
        mime["Reply-To"] = ", ".join(message.reply_to)
    mime["Subject"] = message.subject
    for name, value in message.headers.items():
        mime[name] = value
    if message.text is not None:
        mime.set_content(message.text)
        if message.html is not None:
            mime.add_alternative(message.html, subtype="html")
    elif message.html is not None:
        mime.set_content(message.html, subtype="html")
    for attachment in message.attachments:
        maintype, subtype = _content_type(attachment.content_type)
        mime.add_attachment(attachment.content, maintype=maintype, subtype=subtype, filename=attachment.filename)
    return mime
