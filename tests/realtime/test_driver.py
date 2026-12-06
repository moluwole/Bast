"""`bast.testing.websocket`: an in-process WebSocket client driving any ASGI app."""

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from bast.testing.websocket import WebSocketClosed, WebSocketRejected, connect


async def echo(websocket: WebSocket) -> None:
    await websocket.accept()
    seen = dict(websocket.headers)
    while True:
        try:
            text = await websocket.receive_text()
        except WebSocketDisconnect:
            return
        if text == "headers":
            await websocket.send_json(seen)
        elif text == "bye":
            await websocket.close(code=4001, reason="asked")
            return
        else:
            await websocket.send_text(text)


async def refuse(websocket: WebSocket) -> None:
    await websocket.close(code=4403)


async def deny(websocket: WebSocket) -> None:
    await websocket.send_denial_response(JSONResponse({"error": "no"}, status_code=403))


APP = Starlette(routes=[WebSocketRoute("/echo", echo), WebSocketRoute("/refuse", refuse), WebSocketRoute("/deny", deny)])


async def test_send_and_receive_text_and_json() -> None:
    async with connect(APP, "/echo") as ws:
        await ws.send_text("hi")
        assert await ws.receive_text() == "hi"
        await ws.send_json({"a": 1})
        assert await ws.receive_json() == {"a": 1}


async def test_headers_reach_the_app() -> None:
    async with connect(APP, "/echo", headers={"Origin": "https://example.com"}) as ws:
        await ws.send_text("headers")
        assert (await ws.receive_json())["origin"] == "https://example.com"


async def test_server_close_is_reported_with_its_code() -> None:
    async with connect(APP, "/echo") as ws:
        await ws.send_text("bye")
        with pytest.raises(WebSocketClosed) as closed:
            await ws.receive_text()
        assert (closed.value.code, closed.value.reason) == (4001, "asked")
        assert ws.close_code == 4001


async def test_close_before_accept_is_a_rejection() -> None:
    with pytest.raises(WebSocketRejected) as rejected:
        async with connect(APP, "/refuse"):
            pass
    assert rejected.value.code == 4403


async def test_denial_response_is_a_rejection_with_its_status() -> None:
    with pytest.raises(WebSocketRejected) as rejected:
        async with connect(APP, "/deny"):
            pass
    assert rejected.value.status == 403


async def test_receive_times_out() -> None:
    async with connect(APP, "/echo") as ws:
        with pytest.raises(TimeoutError):
            await ws.receive_text(timeout=0.05)


async def crash_at_connect(scope: object, receive: object, send: object) -> None:
    raise ValueError("boom")


async def crash_later(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.receive_text()
    raise ValueError("later")


async def query(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.send_json({"path": websocket.url.path, "query": websocket.url.query, "cookies": websocket.headers.getlist("cookie")})
    try:
        await websocket.receive_text()
    except WebSocketDisconnect:
        return


async def test_an_app_crashing_before_it_answers_raises_its_error() -> None:
    with pytest.raises(ValueError, match="boom"):
        async with connect(crash_at_connect, "/x"):  # pyright: ignore[reportArgumentType]
            pass


async def test_an_app_crashing_after_accept_raises_its_error_on_exit() -> None:
    app = Starlette(routes=[WebSocketRoute("/later", crash_later)])
    with pytest.raises(ValueError, match="later"):
        async with connect(app, "/later") as ws:
            await ws.send_text("go")
            await ws.closed(timeout=1)


async def test_the_query_string_is_split_off_and_headers_may_repeat() -> None:
    app = Starlette(routes=[WebSocketRoute("/q", query)])
    async with connect(app, "/q?a=1", headers=[("cookie", "a=1"), ("cookie", "b=2")]) as ws:
        assert await ws.receive_json() == {"path": "/q", "query": "a=1", "cookies": ["a=1", "b=2"]}


async def test_no_app_task_outlives_the_block() -> None:
    import asyncio

    before = len(asyncio.all_tasks())
    async with connect(APP, "/echo") as ws:
        await ws.send_text("x")
        await ws.receive_text()
    assert len(asyncio.all_tasks()) == before


async def test_cancelling_the_test_cancels_the_app() -> None:
    import asyncio

    before = len(asyncio.all_tasks())

    async def wait_forever() -> None:
        async with connect(APP, "/echo") as ws:
            await ws.receive_text(timeout=60)

    task = asyncio.create_task(wait_forever())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len(asyncio.all_tasks()) == before


async def test_a_denial_body_is_kept() -> None:
    with pytest.raises(WebSocketRejected) as rejected:
        async with connect(APP, "/deny"):
            pass
    assert b'"no"' in rejected.value.body
