"""`bast.testing.websocket`: an in-process WebSocket client driving any ASGI app."""

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket

from bast.testing.websocket import WebSocketClosed, WebSocketRejected, connect


async def echo(websocket: WebSocket) -> None:
    await websocket.accept()
    seen = dict(websocket.headers)
    while True:
        text = await websocket.receive_text()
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
