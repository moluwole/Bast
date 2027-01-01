"""What the built-in account and API key actions answer (`bast.auth.actions`, `bast.auth.verification`), one type per shape: a
GraphQL client selects their fields. The actions return plain dicts, so REST, MCP and WebSocket answers hold just the keys an
action gave: a `NotRequired` one it left out is absent there, and `null` in GraphQL."""

from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

from bast.models.ids import shown_ref

if TYPE_CHECKING:
    ShownUserId = Any
    ShownOrganizationId = Any
    ShownApiKeyId = Any
else:
    ShownUserId = shown_ref("User")
    ShownOrganizationId = shown_ref("Organization")
    ShownApiKeyId = shown_ref("ApiKey")


class OkResult(TypedDict):
    """The action succeeded, and has nothing else to say."""

    ok: bool


class AuthTokens(TypedDict):
    """The tokens of a sign-in."""

    access_token: str
    refresh_token: str
    token_type: str


class RegisterResult(TypedDict):
    """What signing up answers: the tokens of a first sign-in, or, when the address must be verified first
    (`EMAIL_VERIFICATION=required`), `ok` and `verification` instead."""

    access_token: NotRequired[str]
    refresh_token: NotRequired[str]
    token_type: NotRequired[str]
    ok: NotRequired[bool]
    verification: NotRequired[Literal["sent"]]


class RegisterOrganizationResult(RegisterResult):
    """What signing up with a new organization answers: what signing up does, and the organization's id."""

    organization_id: ShownOrganizationId


class IssuedApiKey(TypedDict):
    """A new API key. `api_key` is the key itself, shown only here."""

    id: ShownApiKeyId
    name: str
    prefix: str
    role: str
    api_key: str


class ApiKeyOut(TypedDict):
    """An API key as its managers see it, without the key. `organization_id` is there only with the `organizations`
    feature."""

    id: ShownApiKeyId
    name: str
    prefix: str
    role: str
    last_used_at: datetime | None
    created_at: datetime
    organization_id: NotRequired[ShownOrganizationId]


class AssignRoleResult(TypedDict):
    """The app-wide role a user was given."""

    user_id: ShownUserId
    role: str
