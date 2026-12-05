"""`TestClient`: an app with its lifespan running, and a raw REST client onto it."""

from contextlib import AsyncExitStack
from types import TracebackType
from typing import TYPE_CHECKING, Self
from urllib.parse import urlsplit

from bast.testing.lifespan import running

if TYPE_CHECKING:
    import httpx

    from bast.app import Bast


class TestClient:
    """Run `app`'s lifespan and give raw HTTP access to it (`.rest`); needs the `testing` extra (httpx)."""

    __test__ = False  # not a pytest test class

    def __init__(self, app: "Bast", *, base_url: str | None = None) -> None:
        self.app = app
        if base_url is None:
            parts = urlsplit(app.settings.app_url)
            base_url = f"{parts.scheme}://{parts.netloc}"
        self.base_url = base_url
        self._stack: AsyncExitStack | None = None
        self._rest: httpx.AsyncClient | None = None

    def _headers(self) -> dict[str, str]:
        """The headers every `.rest` request carries: the caller's credentials (none yet)."""
        return {}

    async def _carry_headers(self, request: "httpx.Request") -> None:
        for name, value in self._headers().items():
            request.headers[name] = value

    @property
    def rest(self) -> "httpx.AsyncClient":
        """The httpx client onto the app, in process; its headers are the caller's."""
        if self._rest is None:
            raise RuntimeError("TestClient is not running: use `async with TestClient(app) as client`")
        return self._rest

    async def __aenter__(self) -> Self:
        import httpx  # only here: building a client is what needs the `testing` extra

        async with AsyncExitStack() as stack:
            self._rest = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=self.app),
                    base_url=self.base_url,
                    event_hooks={"request": [self._carry_headers]},
                )
            )
            await stack.enter_async_context(running(self.app))
            self._stack = stack.pop_all()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        stack, self._stack = self._stack, None
        try:
            if stack is not None:
                await stack.__aexit__(exc_type, exc, tb)
        finally:
            self._rest = None
