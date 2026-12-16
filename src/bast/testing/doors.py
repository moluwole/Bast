"""One adapter per door, each answering a `Result`: REST, GraphQL, the MCP tool door and internal (`run_action`).

Which door serves an action comes from the app itself: `app.specs` (what the doors expose), the REST
routes `bast.rest.plan_routes` plans from them, the `mcp` feature and the action's `tool` marking;
internal-only actions are found in `bast.actions.registry`. A name the app does not have, or a door
that does not serve it, is a mistake in the test: a `LookupError`, never a `Result`.

Nothing here imports httpx or the MCP SDK: the HTTP doors are handed the client's `httpx.AsyncClient`.
Inputs are given as internal takes them (Python values allowed); the HTTP doors send them in their JSON
spelling (`jsonable_input`: Decimal and UUID as strings, datetimes as REST spells them).

An input that is a `TestFile` (or a list of them) makes the request multipart: REST sends each file as
a part named for its input and the other inputs in the `_json` part; GraphQL sends the multipart
request spec (`operations`, `map`, then the files). The MCP tool door takes references only.
"""

import json
import secrets
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final, cast

from bast import actions
from bast._context import Actor
from bast.actions import ActionSpec, runs_with
from bast.doors import ACTION_DOORS, error_details, shown_doors
from bast.errors import BastError, public_code
from bast.graphql import PATH as GRAPHQL_PATH
from bast.graphql import root_field
from bast.mcp import PATH as MCP_PATH
from bast.pipeline import run_action
from bast.rest import RestRoute, plan_routes
from bast.serialization import values_renderer_of
from bast.testing.graphql_docs import data_for, document_for, jsonable_input
from bast.testing.result import ALL_DOORS, Result, Via, status_for
from bast.testing.uploads import TestFile
from bast.uploads.multipart import BASE_FIELD

if TYPE_CHECKING:
    import httpx

    from bast.app import Bast

JSONRPC_VERSION: Final = "2.0"
MCP_HEADERS: Final = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
"""What every MCP request carries: the door answers JSON, and the transport wants both types accepted."""

_QUERY_METHODS: Final = frozenset({"GET", "DELETE"})
INTERNAL_NO_FILES: Final = "TestFile goes through REST and GraphQL only; use upload_reference for internal calls"
MCP_NO_FILES: Final = "MCP takes upload references only: give a reference (bast.testing.upload_reference), not a TestFile"


# --- lookups ---------------------------------------------------------------------------------------


def find_spec(app: "Bast", action: str) -> ActionSpec:
    """The spec of `action`: one the app's doors serve (`app.specs`), else an internal-only one the
    app's features run; `LookupError` when the app has neither."""
    for spec in app.specs:
        if spec.name == action:
            return spec
    spec = actions.registry.get(action)
    if spec is not None and spec.internal and runs_with(spec, app.features):
        return spec
    raise LookupError(f"No action named {action!r} in this app")


def rest_routes(app: "Bast") -> dict[str, RestRoute]:
    """Every REST route of `app`, by action name (none when the app turns the REST door off)."""
    if "rest" not in app.doors:
        return {}
    return {route.spec.name: route for route in plan_routes(app.specs)}


def door_refusal(app: "Bast", spec: ActionSpec, via: Via, routes: Mapping[str, RestRoute] | None = None) -> str | None:
    """Why the `via` door does not serve `spec` (the `LookupError` message), or None when it does."""
    if via == "internal":
        return None
    if spec.internal:
        return f"The {via} door does not serve {spec.name!r}: it is internal-only (call it with via='internal')"
    if via == "tool":
        if "mcp" not in app.features:
            return f"The tool door does not serve {spec.name!r}: {no_mcp()}"
        if not spec.tool:
            return f"The tool door does not serve {spec.name!r}: it is not a tool (mark the action `tool = True`)"
    if via == "websocket" and "realtime" not in app.features:
        return f"The websocket door does not serve {spec.name!r}: this app does not have the 'realtime' feature"
    if via in ACTION_DOORS and via not in app.doors:
        name = "REST" if via == "rest" else "GraphQL"
        return f"The {via} door does not serve {spec.name!r}: this app turns the {name} door off ({shown_doors(app.doors)})"
    if via == "rest" and spec.name not in (rest_routes(app) if routes is None else routes):
        return f"The rest door does not serve {spec.name!r}: it has no REST route"
    return None


def no_mcp() -> str:
    return "this app does not have the 'mcp' feature"


def doors_for(app: "Bast", action: str) -> tuple[Via, ...]:
    """The doors that serve `action` in `app`, in `ALL_DOORS` order (only "internal" for an
    internal-only action); `LookupError` for a name the app does not have."""
    spec = find_spec(app, action)
    routes = rest_routes(app)
    return tuple(via for via in ALL_DOORS if door_refusal(app, spec, via, routes) is None)


# --- REST ------------------------------------------------------------------------------------------


async def call_rest(client: "httpx.AsyncClient", route: RestRoute, inputs: Mapping[str, Any]) -> Result:
    """Send `inputs` (snake_case, as REST takes them) to `route`: its `id_field` fills `{id}`; GET and
    DELETE send the rest as query parameters (None values left out), other methods as a JSON body, or
    as multipart when an input is a `TestFile` (or a list of them): a file part per file, named for
    its input, and the other inputs in the `_json` part."""
    files = files_in(inputs)
    values = cast(dict[str, Any], jsonable_input({key: value for key, value in inputs.items() if key not in files}))
    path = route.path
    if route.id_field is not None:
        if values.get(route.id_field) is None:
            raise ValueError(f"{route.spec.name} needs {route.id_field!r} for its URL ({route.method} {route.path})")
        path = path.replace("{id}", str(values.pop(route.id_field)))
    if route.method in _QUERY_METHODS:
        params = {key: value for key, value in values.items() if value is not None}
        response = await client.request(route.method, path, params=params)
    elif files:
        fields = [(BASE_FIELD, json.dumps(values))] if values else []
        parts = [(key, file) for key, given in files.items() for file in given]
        body, content_type = multipart_body(fields, parts)
        response = await client.request(route.method, path, content=body, headers={"Content-Type": content_type})
    else:
        response = await client.request(route.method, path, json=values)
    return rest_result(response)


def rest_result(response: "httpx.Response") -> Result:
    """A REST response as a `Result`: the standard error body becomes an error, a 204 gives no data."""
    if response.status_code == 204:
        return Result(via="rest", status=204, raw=response)
    body = _json(response, "REST")
    if response.status_code >= 400:
        error = _object(_object(body).get("error"))
        if not error:
            raise AssertionError(f"REST answered {response.status_code} without Bast's error body: {response.text}")
        return _error_result("rest", error, response.status_code, response)
    return Result(via="rest", data=body, status=response.status_code, raw=response)


# --- GraphQL ---------------------------------------------------------------------------------------


async def call_graphql(
    client: "httpx.AsyncClient", app: "Bast", spec: ActionSpec, inputs: Mapping[str, Any], select: str | None
) -> Result:
    """POST the document `document_for` builds from the app's schema; the answer as a `Result`: the
    first error as its `extensions.code` (status 200, as GraphQL answers), else the field's value in
    REST's shape (`data_for`: None for an action returning nothing, whose GraphQL value is `true`).
    A refusal of the request itself in Bast's error body (`{"error": {...}}`: a multipart request over
    the cap, 413, or one the transport refused, 400) is that error, with its own status."""
    files = files_in(inputs)
    if not files:
        document, variables = document_for(app.graphql_schema, spec, inputs, select=select)
        response = await client.post(GRAPHQL_PATH, json={"query": document, "variables": variables})
    else:
        # The multipart request spec: each file's variable is null in `operations`, and `map` says
        # where each file part goes (one `variables.` path per file).
        holes = {key: (None if isinstance(inputs[key], TestFile) else [None] * len(given)) for key, given in files.items()}
        document, variables = document_for(app.graphql_schema, spec, {**inputs, **holes}, select=select)
        names = root_field(spec).arguments
        parts: list[tuple[str, TestFile]] = []
        paths: dict[str, list[str]] = {}
        for key, given in files.items():
            single = isinstance(inputs[key], TestFile)
            for index, file in enumerate(given):
                part = str(len(parts))
                parts.append((part, file))
                paths[part] = [f"variables.{names[key]}" + ("" if single else f".{index}")]
        operations = json.dumps({"query": document, "variables": variables})
        body, content_type = multipart_body([("operations", operations), ("map", json.dumps(paths))], parts)
        response = await client.post(GRAPHQL_PATH, content=body, headers={"Content-Type": content_type})
    body = _object(_json(response, "GraphQL"))
    refused = body.get("error")
    if response.status_code != 200 and isinstance(refused, dict) and "data" not in body and "errors" not in body:
        return _error_result("graphql", cast(dict[str, Any], refused), response.status_code, response)
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        first = _object(cast(list[Any], errors)[0])
        code = _object(first.get("extensions")).get("code")
        if not isinstance(code, str):
            raise AssertionError(f"GraphQL answered an error without Bast's extensions.code: {cast(list[Any], errors)[0]!r}")
        extensions = _object(first.get("extensions"))
        return Result(
            via="graphql",
            error=code,
            message=first.get("message"),
            details=extensions.get("details"),
            status=response.status_code,
            raw=response,
        )
    data = body.get("data")
    if response.status_code != 200 or not isinstance(data, dict):
        raise AssertionError(f"GraphQL answered {response.status_code} without data or errors: {response.text}")
    value = cast(dict[str, Any], data).get(root_field(spec).name)
    return Result(via="graphql", data=data_for(app.graphql_schema, spec, value), raw=response)


async def post_graphql(client: "httpx.AsyncClient", document: str, variables: Mapping[str, Any] | None) -> dict[str, Any]:
    """POST `document` with `variables` (sent as given) and answer the response body, a JSON object."""
    payload: dict[str, Any] = {"query": document}
    if variables is not None:
        payload["variables"] = dict(variables)
    response = await client.post(GRAPHQL_PATH, json=payload)
    body = _json(response, "GraphQL")
    if not isinstance(body, dict):
        raise AssertionError(f"GraphQL answered {response.status_code} with a body that is not an object: {response.text}")
    return cast(dict[str, Any], body)


# --- the MCP tool door -----------------------------------------------------------------------------


async def call_tool(client: "httpx.AsyncClient", name: str, arguments: Mapping[str, Any], rpc_id: int) -> Result:
    """POST a bare JSON-RPC `tools/call` (no `initialize`: the door is stateless) and read its single text
    item: a tool error (`isError`) gives the code's own status, a success 200. A JSON-RPC error in the
    envelope (the request itself was refused) raises `AssertionError` showing it. A `TestFile` input is a
    `ValueError`: MCP takes upload references only."""
    if files_in(arguments):
        raise ValueError(MCP_NO_FILES)
    payload: dict[str, Any] = {
        "jsonrpc": JSONRPC_VERSION,
        "id": rpc_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": jsonable_input(dict(arguments))},
    }
    response = await client.post(MCP_PATH, json=payload, headers=MCP_HEADERS)
    result = _rpc_result(response, f"tools/call {name!r}")
    content = result.get("content")
    items = cast(list[Any], content) if isinstance(content, list) else []
    if len(items) != 1:
        raise AssertionError(f"tools/call {name!r}: expected one content item, got {result}")
    item = _object(items[0])
    text = item.get("text")
    if item.get("type") != "text" or not isinstance(text, str):
        raise AssertionError(f"tools/call {name!r}: expected a text item, got {items[0]!r}")
    try:
        body: Any = json.loads(text)
    except ValueError:
        raise AssertionError(f"tools/call {name!r}: the text item is not JSON: {text!r}") from None
    if result.get("isError"):
        error = _object(_object(body).get("error"))
        if not error:
            raise AssertionError(f"tools/call {name!r}: a tool error without Bast's error body: {body!r}")
        return _error_result("tool", error, status_for(str(error.get("code"))), response)
    return Result(via="tool", data=body, status=200, raw=response)


async def list_tools(client: "httpx.AsyncClient", rpc_id: int) -> list[dict[str, Any]]:
    """The door's `tools/list` answer: one definition (name, description, inputSchema, ...) per tool."""
    payload: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "id": rpc_id, "method": "tools/list", "params": {}}
    response = await client.post(MCP_PATH, json=payload, headers=MCP_HEADERS)
    tools = _rpc_result(response, "tools/list").get("tools")
    if not isinstance(tools, list):
        raise AssertionError(f"tools/list: expected a list of tools, got {tools!r}")
    return cast(list[dict[str, Any]], tools)


def _rpc_result(response: "httpx.Response", what: str) -> dict[str, Any]:
    envelope = _json(response, "The MCP door")
    result = _object(_object(envelope).get("result"))
    if "error" in _object(envelope) or not result:
        raise AssertionError(f"{what}: the MCP door refused the request ({response.status_code}): {envelope!r}")
    return result


# --- internal --------------------------------------------------------------------------------------


async def call_internal(
    spec: ActionSpec,
    inputs: Mapping[str, Any],
    *,
    actor: Actor,
    organization_id: int | None,
    credential_id: str | None = None,
) -> Result:
    """Run `spec` through `run_action(..., via="internal")`; the result rendered as the JSON values REST sends
    (`serialization.values_renderer_of`: a typed result by its declared type, anything else by `to_jsonable`;
    inside the action, as REST renders it), so `data` is what REST sends. A `BastError` becomes an error
    `Result` with REST's status and details; anything else propagates. Its message is always the
    error's own, even for a 5xx error, whose real message REST hides behind a generic one. A
    `TestFile` input is a `ValueError`: internal calls take upload references. `credential_id`: the app's
    credential id the caller came with (`Caller.credential_id`), the action's `ctx.credential_id`."""
    if files_in(inputs):
        raise ValueError(INTERNAL_NO_FILES)
    try:
        data = await run_action(
            spec, dict(inputs), actor=actor, organization_id=organization_id, via="internal", render=values_renderer_of(spec),
            credential_id=credential_id,
        )
    except BastError as exc:
        return internal_error(exc)
    return Result(via="internal", data=data)


def internal_error(exc: BastError) -> Result:
    """`exc` as an internal error `Result`: the code a client is shown (`public_code`), its own message, REST's
    status and details."""
    code = public_code(exc.code)
    return Result(via="internal", error=code, message=exc.message, details=error_details(exc), status=exc.status)


# --- shared ----------------------------------------------------------------------------------------


def files_in(inputs: Mapping[str, Any]) -> dict[str, list[TestFile]]:
    """The inputs that are a `TestFile`, or a non-empty list or tuple of them, each as its list of files.
    ValueError for a `TestFile` anywhere else (in a list with other items, inside a dict): no door
    takes one there."""
    found: dict[str, list[TestFile]] = {}
    for key, value in inputs.items():
        if isinstance(value, TestFile):
            found[key] = [value]
        elif isinstance(value, list | tuple) and value and all(isinstance(item, TestFile) for item in _items(value)):
            found[key] = cast(list[TestFile], list(_items(value)))
        elif _holds_test_file(value):
            raise ValueError(
                f"A TestFile must be an input's whole value, or every item of a list ({key!r} holds one elsewhere)"
            )
    return found


def _holds_test_file(value: Any) -> bool:
    if isinstance(value, TestFile):
        return True
    if isinstance(value, dict):
        return any(_holds_test_file(item) for item in cast(dict[Any, Any], value).values())
    if isinstance(value, list | tuple):
        return any(_holds_test_file(item) for item in _items(value))
    return False


def _items(value: Any) -> list[Any] | tuple[Any, ...]:
    return cast(list[Any] | tuple[Any, ...], value)


def multipart_body(fields: list[tuple[str, str]], files: list[tuple[str, TestFile]]) -> tuple[bytes, str]:
    """A `multipart/form-data` body of `fields` then `files`, and its Content-Type. A file with no
    filename is sent with an empty one (still a file part), which the doors read as no filename."""
    boundary = secrets.token_hex(16)
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(_part_head(boundary, name, None, None) + value.encode() + b"\r\n")
    for name, file in files:
        chunks.append(_part_head(boundary, name, file.filename or "", file.content_type) + file.content + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _part_head(boundary: str, name: str, filename: str | None, content_type: str | None) -> bytes:
    disposition = f'form-data; name="{_quoted(name)}"'
    if filename is not None:
        disposition += f'; filename="{_quoted(filename)}"'
    head = f"--{boundary}\r\nContent-Disposition: {disposition}\r\n"
    if content_type is not None:
        head += f"Content-Type: {_no_line_break(content_type)}\r\n"
    return (head + "\r\n").encode()


def _quoted(value: str) -> str:
    """`value` as a quoted-string's content: backslash and quote escaped."""
    return _no_line_break(value).replace("\\", "\\\\").replace('"', '\\"')


def _no_line_break(value: str) -> str:
    """`value`, which goes in a part's header; ValueError for a line break, which no header may hold."""
    if "\r" in value or "\n" in value:
        raise ValueError("A multipart part's name, filename or content type cannot hold a line break")
    return value


def _json(response: "httpx.Response", door: str) -> Any:
    try:
        return response.json()
    except ValueError:
        raise AssertionError(f"{door} answered {response.status_code} with a body that is not JSON: {response.text}") from None


def _object(value: Any) -> dict[str, Any]:
    """`value` when it is a JSON object, else an empty one."""
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _error_result(via: Via, error: dict[str, Any], status: int, response: "httpx.Response") -> Result:
    return Result(
        via=via,
        error=str(error.get("code")),
        message=error.get("message"),
        details=error.get("details"),
        status=status,
        raw=response,
    )
