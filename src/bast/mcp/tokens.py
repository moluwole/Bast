"""Personal MCP tokens: the `McpToken` model and the material of a token (no SDK code is imported here)."""

import re
import secrets
import string
from datetime import datetime
from typing import TYPE_CHECKING, Final

from bast.auth.models import User
from bast.auth.tokens import hash_token
from bast.models.base import Model
from bast.models.fields import field

if TYPE_CHECKING:
    from bast.organizations.models import Organization  # only with the `organizations` feature

MCP_TOKEN_HEAD: Final = "bast_mcp"
"""What every personal MCP token starts with."""

MCP_TOKEN_PREFIX_LENGTH: Final = 8
MCP_TOKEN_SECRET_LENGTH: Final = 32
# No `_`, so `bast_mcp_<prefix>_<secret>` splits unambiguously, and it parses as neither an API key nor a JWT.
_ALPHABET: Final = string.ascii_letters + string.digits
_TOKEN_RE: Final = re.compile(
    rf"{MCP_TOKEN_HEAD}_([A-Za-z0-9]{{{MCP_TOKEN_PREFIX_LENGTH}}})_[A-Za-z0-9]{{{MCP_TOKEN_SECRET_LENGTH}}}"
)


class McpToken(Model):
    """A personal token an AI client uses on the MCP door to act as `user`, in one organization.

    Global (read before an organization is known, like `ApiKey`): code reading it filters by organization
    itself. Looked up by `prefix`; `secret_hash` is the sha256 hex of the full token. Revoking deletes the row.
    """

    user: User
    user_id: int
    organization: "Organization" = field(requires="organizations")
    name: str = field(max_length=200)
    prefix: str = field(unique=True, max_length=16)
    secret_hash: str = field(hidden=True, max_length=64)
    expires_at: datetime | None = None

    class Meta:
        table = "bast_mcp_tokens"
        global_model = True
        requires = ("auth", "mcp")


def new_mcp_token() -> tuple[str, str, str]:
    """A fresh personal token: (plaintext `bast_mcp_<prefix8>_<secret32>`, prefix, sha256 hex of the plaintext).

    Show the plaintext once; store only the prefix and the hash.
    """
    prefix = "".join(secrets.choice(_ALPHABET) for _ in range(MCP_TOKEN_PREFIX_LENGTH))
    secret = "".join(secrets.choice(_ALPHABET) for _ in range(MCP_TOKEN_SECRET_LENGTH))
    plaintext = f"{MCP_TOKEN_HEAD}_{prefix}_{secret}"
    return plaintext, prefix, hash_token(plaintext)


def parse_mcp_token(value: str) -> str | None:
    """The prefix of a well-formed personal MCP token, or None."""
    match = _TOKEN_RE.fullmatch(value)
    return match.group(1) if match else None
