"""The one email address rule: what `Message` may be sent to, and what `auth` accepts as an account's
email, so every address Bast accepts can be mailed. Imports nothing from the mail feature."""

import re
from email.utils import getaddresses
from typing import Final

# Every character str.splitlines() ends a line at (\r \n \x0b \x0c \x1c \x1d \x1e \x85 U+2028 U+2029)
# plus NUL and the other C0 controls and DEL: none may reach a header or an SMTP/API field.
FORBIDDEN: Final = frozenset(map(chr, range(32))) | {"\x7f", "\x85", "\u2028", "\u2029"}
# RFC 5322 specials an accepted addr-spec, or a display name outside its quotes, may not hold. The strict
# parser (later 3.12 patch releases, 3.13+) refuses them and 3.12.3's lenient one does not, so the rule is
# stated here rather than left to whichever parser is installed. "." stays: "a.b@x.com", "Ada L. <...>".
_SPECIALS: Final = frozenset('"\\(),:;<>@[]')
_QUOTED_STRING: Final = re.compile(r'"(?:[^"\\]|\\.)*"')


def check_address(what: str, value: str, *, bare: bool = False) -> None:
    """Raise ValueError (naming `what`, never quoting `value`) unless `value` is an address: `a@b.co`,
    or with `bare=False` also `Name <a@b.co>` or `"Name, Inc." <a@b.co>`.

    The addr-spec has exactly one "@", a local part and a domain, no whitespace and no other special
    (`"` `\\` `(` `)` `,` `:` `;` `<` `>` `[` `]`), so no domain literal (`a@[127.0.0.1]`) and no quoted local
    part. A display name may hold those specials only inside double quotes."""
    if any(char in FORBIDDEN for char in value):
        raise ValueError(f"{what} is not a valid address (no line breaks or control characters)")
    # Without `strict` (older 3.12 patch releases) the parser is lenient, so the addr-spec is checked below too.
    parsed = getaddresses([value])
    spec = parsed[0][1] if len(parsed) == 1 else ""
    local, _, domain = spec.partition("@")
    # The parser forgives whitespace inside the addr-spec ("a@ x.com"), so the raw text must be the
    # addr-spec itself or end in "<addr-spec>".
    exact = value.strip() == spec or (not bare and value.rstrip().endswith(f"<{spec}>"))
    if not exact or spec.count("@") != 1 or not local or not domain or any(c.isspace() for c in spec):
        raise ValueError(f"{what} is not a valid address")
    name = "" if value.strip() == spec else value.rstrip()[: -len(spec) - 2]
    if any(c in _SPECIALS for c in local + domain) or any(c in _SPECIALS for c in _QUOTED_STRING.sub("", name)):
        raise ValueError(f"{what} is not a valid address")
