"""Static files: hashed names and cache headers, and nothing served from outside the directory."""

import os
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from bast.views.static import IMMUTABLE, REVALIDATE, StaticFiles, hashed_name, safe_parts

CSS = b"body { color: red }\n"


def _tree(tmp_path: Path) -> Path:
    static = tmp_path / "static"
    (static / "css").mkdir(parents=True)
    (static / "css" / "app.css").write_bytes(CSS)
    (static / "robots.txt").write_text("User-agent: *\n")
    (static / ".env").write_text("SECRET=1\n")
    (static / ".git").mkdir()
    (static / ".git" / "config").write_text("[core]\n")
    (tmp_path / "settings.py").write_text("APP_KEY = 'nope'\n")
    return static


def _client(files: StaticFiles) -> httpx.AsyncClient:
    app = Starlette(routes=[Route("/static/{path:path}", files.serve, methods=["GET"])])
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test")


def test_hashed_name() -> None:
    assert hashed_name("css/app.css", "3f2a1b9c0d4e5f6a") == "css/app.3f2a1b9c0d4e.css"
    assert hashed_name("LICENSE", "abcdefabcdef00") == "LICENSE.abcdefabcdef"


@pytest.mark.parametrize("path", ["", "../x", "a/../b", "./a", "a//b", ".env", "a/.git/config", "a\\b", "a\x00b"])
def test_unsafe_paths_are_refused(path: str) -> None:
    assert safe_parts(path) is None


async def test_hashed_url_is_served_immutable(tmp_path: Path) -> None:
    files = StaticFiles.load(_tree(tmp_path), "/static", debug=False)
    url = files.url("css/app.css")
    assert url.startswith("/static/css/app.") and url.endswith(".css") and url != "/static/css/app.css"
    async with _client(files) as client:
        response = await client.get(url)
    assert response.status_code == 200
    assert response.content == CSS
    assert response.headers["cache-control"] == IMMUTABLE
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-type"].startswith("text/css")


async def test_plain_name_is_served_revalidated_and_304s(tmp_path: Path) -> None:
    files = StaticFiles.load(_tree(tmp_path), "/static", debug=False)
    async with _client(files) as client:
        response = await client.get("/static/css/app.css")
        assert response.status_code == 200
        assert response.headers["cache-control"] == REVALIDATE
        etag = response.headers["etag"]
        again = await client.get("/static/css/app.css", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.content == b""


async def test_a_changed_file_gets_a_new_name(tmp_path: Path) -> None:
    static = _tree(tmp_path)
    before = StaticFiles.load(static, "/static", debug=False).url("css/app.css")
    (static / "css" / "app.css").write_bytes(b"body { color: blue }\n")
    assert StaticFiles.load(static, "/static", debug=False).url("css/app.css") != before


async def test_debug_serves_plain_names_and_new_files(tmp_path: Path) -> None:
    static = _tree(tmp_path)
    files = StaticFiles.load(static, "/static", debug=True)
    assert files.url("css/app.css") == "/static/css/app.css"
    (static / "new.js").write_text("1")
    async with _client(files) as client:
        response = await client.get("/static/new.js")
    assert response.status_code == 200
    assert response.headers["cache-control"] == REVALIDATE


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize(
    "path",
    [
        "/static/.env",
        "/static/.git/config",
        "/static/../settings.py",
        "/static/%2e%2e/settings.py",
        "/static/css/%2e%2e/%2e%2e/settings.py",
        "/static/css/..%2f..%2fsettings.py",
        "/static/css%5c..%5c..%5csettings.py",
        "/static/nope.css",
        "/static/css",
        "/static/",
    ],
)
async def test_traversal_hidden_and_missing_are_404(tmp_path: Path, debug: bool, path: str) -> None:
    files = StaticFiles.load(_tree(tmp_path), "/static", debug=debug)
    async with _client(files) as client:
        response = await client.get(path)
    assert response.status_code == 404
    assert b"SECRET" not in response.content and b"APP_KEY" not in response.content


@pytest.mark.parametrize("debug", [False, True])
async def test_symlinks_out_of_the_directory_are_not_served(tmp_path: Path, debug: bool) -> None:
    static = _tree(tmp_path)
    os.symlink(tmp_path / "settings.py", static / "settings.py")
    os.symlink(tmp_path, static / "up")
    os.symlink(static / ".env", static / "env.txt")  # inside, but to a hidden file
    files = StaticFiles.load(static, "/static", debug=debug)
    assert "settings.py" not in files.by_name and "env.txt" not in files.by_name
    async with _client(files) as client:
        for path in ("/static/settings.py", "/static/up/settings.py", "/static/env.txt"):
            response = await client.get(path)
            assert response.status_code == 404, path


async def test_hidden_files_are_left_out_of_the_manifest(tmp_path: Path) -> None:
    files = StaticFiles.load(_tree(tmp_path), "/static", debug=False)
    assert set(files.by_name) == {"css/app.css", "robots.txt"}


async def test_no_directory_serves_nothing(tmp_path: Path) -> None:
    files = StaticFiles.load(tmp_path / "missing", "/static", debug=False)
    assert files.url("a.css") == "/static/a.css"
    async with _client(files) as client:
        assert (await client.get("/static/a.css")).status_code == 404
