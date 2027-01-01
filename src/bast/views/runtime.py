"""What the `views` feature installs (`bast.hooks.Hooks.views`): the templates, the static files, and, with `auth`,
the cookie sign-in's session store and cookie names."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from bast.csrf import CsrfConfig
from bast.views.cookies import CookieNames
from bast.views.engine import Templates
from bast.views.static import StaticFiles

if TYPE_CHECKING:
    from bast.actions import ActionSpec
    from bast.views.sessions import SessionStore  # imports the account models: only with `auth`


@dataclass
class ViewsRuntime:
    templates: Templates
    static: StaticFiles
    cookies: CookieNames
    sessions: "SessionStore | None"
    """The session store; None without `auth` (no sign-in: every page visitor is anonymous)."""
    cross_site: CsrfConfig | None
    """The cross-site rules page posts must pass (`bast.csrf`), credentials never exempt; None with
    `CSRF_PROTECTION=false` (the CSRF token is still required)."""
    login: "ActionSpec | None" = None
    """The app's served `Login` override, whose hooks the cookie sign-in runs too; None when the app serves none
    (no override, or `auth_actions={"login": False}` turned it off with the built-in)."""
