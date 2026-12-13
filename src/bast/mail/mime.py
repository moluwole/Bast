"""Build the RFC 5322 message for a `Message`; shared by the transports that send raw mail
(SMTP, SES). Nothing here is specific to one transport."""

from email.errors import MessageError
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

from bast.mail.message import Message, check_attachment, parse_media_type
from bast.mail.transport import PermanentMailError

# What the `email` header parser raises, on some CPython patch releases, for a value it should refuse:
# 3.12.3 (Ubuntu 24.04's system Python) IndexError on an empty domain ("shop@", "<x@"); every 3.12
# AttributeError or UnboundLocalError on an unterminated domain literal ("a@[").
_PARSER_CRASHES = (IndexError, AttributeError, UnboundLocalError)


def check_attachments(message: Message) -> None:
    """Every transport's last check before a request: an attachment changed after `Attachment` checked
    it (its filename or content type would reach a part header) is a `PermanentMailError`."""
    for attachment in message.attachments:
        problem: str | None = None
        try:
            check_attachment(attachment.filename, attachment.content_type)
        except ValueError as error:
            problem = str(error)
        if problem is not None:  # raised outside the `except`, so the exception has no __context__
            raise PermanentMailError(f"The message has an unsafe attachment: {problem}")


def build_mime(message: Message, *, sender: str) -> EmailMessage:
    """The MIME message for `message` sent from `sender`.

    `From` is `sender` (the resolved address, not `message.sender`). Bcc recipients get no header
    and tags are not written: both belong to the envelope or the provider, not the message.
    `Date` and `Message-ID` (domain of the sender) are added unless `message.headers` has them.

    A message the `email` package refuses (a ValueError: a header it will not write, or one its parser
    crashes on) is a `PermanentMailError`, so a queued job is parked rather than retried."""
    check_attachments(message)
    try:
        return _build(message, sender=sender)
    except ValueError as error:
        kind = type(error).__name__
    # raised outside the `except`, so the exception has no __context__ (it may quote the message)
    raise PermanentMailError(f"The message could not be built as MIME ({kind})")


def serialize(mime: EmailMessage, *, linesep: str = "\r\n") -> bytes:
    """`mime` as bytes with `linesep` line ends. A header the `email` package refuses to write (its own
    check for a line break in a folded header: a `MessageError`) is a `PermanentMailError`: the same
    message fails the same way on every retry."""
    try:
        return mime.as_bytes(policy=mime.policy.clone(linesep=linesep))
    except MessageError:
        pass
    # raised outside the `except`, so the exception has no __context__ (it quotes the refused header)
    raise PermanentMailError("The message could not be written as MIME (a header the email package refuses)")


def _set(mime: EmailMessage, name: str, value: str) -> None:
    """`mime[name] = value`, with a parser crash (`_PARSER_CRASHES`) made the ValueError it should be."""
    try:
        mime[name] = value
    except _PARSER_CRASHES:
        raise ValueError(f"The {name} header could not be parsed") from None


def _build(message: Message, *, sender: str) -> EmailMessage:
    domain = None
    if not any(name.lower() == "message-id" for name in message.headers):
        # Checked before any header is parsed, so a sender with no domain is this refusal on every Python.
        local, at, domain = parseaddr(sender)[1].rpartition("@")
        if not (local and at and domain):  # make_msgid would fall back to this host's name, which a message must not reveal
            raise PermanentMailError("The sender address has no domain to make the Message-ID from")
    mime = EmailMessage()
    _set(mime, "From", sender)
    _set(mime, "To", ", ".join(message.to))
    if message.cc:
        _set(mime, "Cc", ", ".join(message.cc))
    if message.reply_to:
        _set(mime, "Reply-To", ", ".join(message.reply_to))
    _set(mime, "Subject", message.subject)
    for name, value in message.headers.items():
        _set(mime, name, value)
    if mime["Date"] is None:
        _set(mime, "Date", formatdate(usegmt=True))
    if domain is not None:
        _set(mime, "Message-ID", make_msgid(domain=domain))
    if message.text is not None:
        mime.set_content(message.text)
        if message.html is not None:
            mime.add_alternative(message.html, subtype="html")
    elif message.html is not None:
        mime.set_content(message.html, subtype="html")
    for attachment in message.attachments:
        # Checked above (`check_attachments`), so it parses; its parameters (a charset) go on the part.
        maintype, subtype, params = parse_media_type(attachment.content_type)
        params = {k: v for k, v in params.items() if k.lower() != "name" and not k.lower().startswith("filename")}
        mime.add_attachment(
            attachment.content, maintype=maintype, subtype=subtype, filename=attachment.filename, params=params or None
        )
    return mime
