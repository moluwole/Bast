"""Server-rendered pages (the `views` feature): templates, page routes, static files and cookie sign-in.

    from bast.views import Page, form, page

    @page("/orders/{order_id:int}")
    async def show_order(page: Page, order_id: int):
        order = await page.run("get_order", order_id=order_id)
        return await page.render("orders/show.html", order=order)

- Pages and forms: `bast.views.pages` (a page's only data access is `page.run`, through the pipeline).
- Templates: `bast.views.engine` (Jinja2, autoescaped; `trusted_html` is the one way to show raw HTML).
- Static files: `bast.views.static` (hashed names, cache headers).
- Cookie sign-in (with `auth`): `bast.views.sessions` and `bast.views.signin`.

`render(name, **context)` renders a template outside a request (an email, a preview). Turn the feature on with
`"views"` in `features`; it needs the `views` extra (`pip install 'Bast[views]'`).
"""

from typing import Any

from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.views.cookies import SignedInUser
from bast.views.engine import trusted_html
from bast.views.pages import Page, Redirect, Rendered, Values, form, page

__all__ = ["Page", "Redirect", "Rendered", "SignedInUser", "Values", "form", "page", "render", "trusted_html"]


async def render(template: str, /, **context: Any) -> str:
    """The template `template` rendered with `context`, outside any request (no signed-in user, no CSRF token): for
    an email or a preview. `ConfigurationError` when the app does not have the `views` feature."""
    runtime = get_hooks().views
    if runtime is None:
        raise ConfigurationError("rendering a template needs the 'views' feature: add it to features in config/app.py")
    return await runtime.templates.render(template, context)
