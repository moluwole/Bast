"""The `views` feature's model: a signed-in browser session, when sessions are kept in the database."""

from datetime import datetime
from typing import ClassVar

from bast.auth.models import User
from bast.models.base import Model
from bast.models.fields import field


class BrowserSession(Model):
    """One signed-in browser (cookie sign-in, `SESSION_STORE=database`).

    The browser holds a random id in its session cookie; only the id's sha256 (`token_hash`) is stored, so a copy of
    the table signs nobody in. `generation` is the user's `session_generation` at sign-in: a sign-out everywhere
    increments the user's, which ends this session. `selected_organization_id` is the organization pages act in (with
    `organizations`), re-checked against the user's memberships on every request. `csrf_secret` is the secret the
    session's form tokens are made from. `remembered`: signed in with "keep me signed in", so the session is exempt
    from `SESSION_IDLE_TIMEOUT` and lasts until `expires_at`. A global model: it is read before any organization is
    known.
    """

    user: User
    user_id: int
    token_hash: str = field(unique=True, hidden=True, max_length=64)
    generation: int = field(default=0, hidden=True, read_only=True)
    selected_organization_id: int | None = None
    csrf_secret: str = field(hidden=True, max_length=64)
    last_seen_at: datetime
    expires_at: datetime
    remembered: bool = field(default=False, hidden=True, read_only=True)

    _bast_server_defaults: ClassVar[dict[str, str]] = {"remembered": "0"}  # PostgreSQL reads '0' as false

    class Meta:
        global_model = True
        requires = ("auth", "views")
