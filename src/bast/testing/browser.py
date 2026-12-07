"""`Browser`: the app's pages as a browser sees them (the `views` feature), from `TestClient.browser()`.

    async with TestClient(app) as client:
        browser = client.browser()
        await browser.sign_in("ada@example.com", "a long passphrase")
        page = await browser.get("/orders")
        page.assert_contains("Order #1")
        done = await browser.submit("/orders/1/approve")
        done.assert_redirects_to("/orders/1")

A browser keeps its cookies (the session cookie, the anonymous CSRF cookie) between requests, and `submit` adds
the CSRF token of the last page it loaded, as the page's own form would. Each `browser()` is a separate browser:
two of them are two people (or one person's laptop and phone). Every request goes to the running app in process.
"""

import re
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    import httpx

    from bast.app import Bast

_CSRF_INPUT: Final = re.compile(r'<input[^>]*name="_csrf"[^>]*value="([^"]+)"')
CSRF_FIELD: Final = "_csrf"


class PageResult:
    """One page response: its status, HTML and redirect, with assertions that say what was on the page."""

    __test__ = False

    def __init__(self, response: "httpx.Response") -> None:
        self.response = response

    @property
    def status(self) -> int:
        """The HTTP status."""
        return self.response.status_code

    @property
    def html(self) -> str:
        """The body as text (HTML, or plain text for a `*.txt` template)."""
        return self.response.text

    @property
    def location(self) -> str | None:
        """Where a redirect goes (None when the response is not one)."""
        return self.response.headers.get("location")

    def assert_status(self, status: int) -> "PageResult":
        """The status is `status` (the failure shows the start of the page)."""
        assert self.status == status, f"expected status {status}, got {self.status}: {self.html[:500]!r}"
        return self

    def assert_contains(self, text: str) -> "PageResult":
        """`text` appears in the page exactly as given (so `<` in `text` must appear as markup, not escaped)."""
        assert text in self.html, f"{text!r} is not on the page (status {self.status}): {self.html[:1000]!r}"
        return self

    def assert_not_contains(self, text: str) -> "PageResult":
        """`text` does not appear in the page."""
        assert text not in self.html, f"{text!r} is on the page (status {self.status})"
        return self

    def assert_redirects_to(self, location: str) -> "PageResult":
        """The response is a redirect to exactly `location`."""
        assert self.status in (301, 302, 303, 307, 308), f"expected a redirect, got {self.status}: {self.html[:500]!r}"
        assert self.location == location, f"expected a redirect to {location!r}, got {self.location!r}"
        return self

    def csrf_token(self) -> str | None:
        """The CSRF token in the page's first form (None when it has none)."""
        match = _CSRF_INPUT.search(self.html)
        return None if match is None else match.group(1)


class Browser:
    """A browser onto the running app (see the module docstring). Made by `TestClient.browser()`."""

    __test__ = False

    def __init__(self, client: "httpx.AsyncClient", *, sign_in_path: str, session_cookie: str) -> None:
        self._client = client
        self._sign_in_path = sign_in_path
        self._session_cookie = session_cookie
        self._token: str | None = None

    @property
    def http(self) -> "httpx.AsyncClient":
        """The underlying httpx client (its cookie jar is this browser's)."""
        return self._client

    @property
    def signed_in(self) -> bool:
        """Whether the browser holds a session cookie (the server may still have ended the session)."""
        return any(cookie.name == self._session_cookie for cookie in self._client.cookies.jar)

    def _seen(self, response: "httpx.Response") -> PageResult:
        result = PageResult(response)
        token = result.csrf_token()
        if token is not None:
            self._token = token
        return result

    async def get(self, path: str, *, params: Any = None, headers: dict[str, str] | None = None) -> PageResult:
        """Load the page at `path` (redirects are not followed: assert on them, or `get` the location)."""
        return self._seen(await self._client.get(path, params=params, headers=headers))

    async def submit(
        self,
        path: str,
        data: dict[str, str] | None = None,
        *,
        csrf: bool = True,
        token_from: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> PageResult:
        """Post the form `data` to `path`, with the CSRF token of the last page loaded (or of the page at
        `token_from`, loaded now); `csrf=False` posts without one (to test the refusal)."""
        values = dict(data or {})
        if csrf and CSRF_FIELD not in values:
            if token_from is not None:
                await self.get(token_from)
            if self._token is None:
                raise AssertionError(f"No page with a form was loaded before posting to {path}: get one first")
            values[CSRF_FIELD] = self._token
        return self._seen(await self._client.post(path, data=values, headers=headers))

    async def sign_in(self, email: str, password: str, *, next: str = "/") -> PageResult:
        """Sign in through the sign-in page, as a person would: load the form, post it."""
        await self.get(self._sign_in_path)
        return await self.submit(self._sign_in_path, {"email": email, "password": password, "next": next})

    async def sign_out(self) -> PageResult:
        """Sign out (the token comes from the last page loaded, or from the sign-in page)."""
        if self._token is None:
            await self.get(self._sign_in_path)
        return await self.submit("/sign-out")

    async def aclose(self) -> None:
        """Close the browser's client (the app keeps running)."""
        await self._client.aclose()


def check_templates(app: "Bast | None" = None) -> None:
    """Fail (an `AssertionError` listing each one) when a template of the running app does not compile: a syntax
    error, an unknown filter or test, or escaping turned off. Put it in a test so a broken template fails CI:

        def test_templates_compile(client: TestClient) -> None:
            check_templates()

    `app` is only checked to have the `views` feature; the templates are the installed app's."""
    from bast.errors import ConfigurationError
    from bast.hooks import get_hooks

    if app is not None and "views" not in app.features:
        raise ConfigurationError("check_templates() needs the 'views' feature: add it to features in config/app.py")
    runtime = get_hooks().views
    if runtime is None:
        raise ConfigurationError("check_templates() needs an app with the 'views' feature built in this process")
    problems = runtime.templates.check()
    assert not problems, "Templates that do not compile:\n" + "\n".join(f"  {problem}" for problem in problems)
