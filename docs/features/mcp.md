# MCP (AI tools)

The `mcp` feature serves **the actions you mark as tools to AI clients** over
[MCP](https://modelcontextprotocol.io) (the Model Context Protocol) at `/mcp`, next to `/api` and
`/graphql`. A tool call runs through the same pipeline as a REST call: the same caller, organization,
policy, transaction, audit entry and events. An agent that connects acts as exactly the person (or
API key) whose credentials it holds, with no more rights; with `auth` on, a person can give it a
[personal MCP token](mcp-tokens.md). It works with any MCP client that speaks Streamable HTTP; none is
special-cased. A client that can only sign in with OAuth, such as ChatGPT or a Claude workspace, signs in
through [OAuth](mcp-oauth.md) with the `oauth` feature.

Read [AI safety](../ai-safety.md) before you mark anything.

## Turning it on

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "mcp"]
```

Needs: nothing in `features` beyond `"mcp"`. A tool that reads or writes records needs `database`,
and callers other than anonymous ones need `auth` (and `organizations` for tenancy), exactly as on REST.
Personal MCP tokens need `auth` as well, and add one table, `bast_mcp_tokens` (see
[Personal MCP tokens](mcp-tokens.md)).
`pip install "Bast[mcp]"` installs the official MCP SDK; without it, startup stops with
`'mcp' needs: pip install 'Bast[mcp]'`. The settings are `MCP_TOKEN_DEFAULT_TTL_DAYS` and
`MCP_TOKEN_MAX_PER_USER`, both for personal tokens. The path, `/mcp`, is fixed.

With `mcp` off, nothing is imported, mounted or checked.

## A basic example

The shop offers order approval to agents. `tool = True` marks the action, and `tool_description` is
the text an AI client reads to decide when to call it:

```python title="examples/shop/actions.py"
--8<-- "examples/shop/actions.py:events-approve-order"
```

An MCP client calls it as the `approve_order` tool with an `order_id` argument, sending the same
credentials it would send to REST:

```sh
curl -s https://shop.example.com/mcp \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"approve_order","arguments":{"order_id":7}}}'
```

Illustrative: an MCP client runs the initialize handshake and builds these calls for you.

## Marking tools

**Only actions you mark become tools.** Marking is the only way an action reaches an agent. Set
`tool = True` on an action, and optionally `tool_description`.

`tool_description` is the tool's description; when it is not set, or is empty, the action's docstring
is used. Setting `tool_description` without `tool = True` is a startup error, as is `tool = True` on an
`internal` action. An action that is not marked is invisible to the door, and calling its name is a tool
error `not_found`.

Generated CRUD actions are marked per model with `Meta.tools`, a subset of `Meta.expose`:

```python
class Customer(Model):
    name: str
    email: str

    class Meta:
        expose = ["list", "get", "create"]
        tools = ["list", "get", "create"]   # a subset of expose: an operation not exposed cannot be a tool
```

Naming an operation in `Meta.tools` that is not in `Meta.expose` stops startup, and so does an
operation that is not one of `list`, `get`, `create`, `update`, `delete`. Leave an operation out of
`Meta.tools` and it stays a REST and GraphQL operation only.

## What a tool looks like

`tools/list` answers every marked action, to every caller, with no credentials needed (a tool's name and
schema are no more secret than a REST route or the GraphQL schema). There is no paging and no hiding of
tools per caller. Each tool has:

- a **name**: the action's name (`approve_order`, `checkout`; generated ones are `list_customers`,
  `get_customer`, `create_customer`, `update_customer`, `delete_customer`);
- a **description**: `tool_description`, else the docstring;
- an **input schema**: the JSON Schema of the action's input, the same validation REST applies. A record
  parameter is an id argument named after the parameter (`order_id` for `order: Order`), where REST puts
  the id in the path. A generated `get`, `update` or `delete` takes the id the same way: `customer_id` for
  a `Customer`, with the fields to change beside it for `update`;
- **hints** for the client, set only where Bast knows: `readOnlyHint: true` for an action with
  `mutates = False`, `destructiveHint: true` for a generated delete, `destructiveHint: false` for a
  generated create, and nothing for any other action. Hints are advice to the client; they enforce nothing.
- an **output schema**, when the action is declared to return one object class: a Pydantic model (not a
  Bast model), a dataclass or a `TypedDict`. It is the JSON Schema of the class as REST sends it, so a hidden
  field is not in it. A tool that returns `X | None`, `list[X]`, a record, a `dict` or a scalar declares none.

## What a tool returns

A tool's **result** is one text item holding exactly the JSON REST would send (`null` when the action
returns nothing). For a tool with an output schema, the result also carries `structuredContent`: the same
JSON as the text item, as an object, so a client reads fields without parsing text. A tool without an output
schema has text only.

The JSON has the declared fields and nothing else. A Bast model inside the result is dumped through its
output model, so a hidden field never leaves, and a key a `TypedDict` does not declare is dropped. A value
that does not match the declared type (a `dict` returned where a model is declared) is a tool error with
`internal_error`, and no structured content: see [typed results](../how-to/rest-and-graphql.md#typed-results-payloads-value-objects-and-read-models).

## Connecting a client

Point any Streamable HTTP MCP client at `https://<host>/mcp`. The URL is exactly `/mcp`, with no trailing
slash: `/mcp/` is a `404`. Send the credentials as on REST, in HTTP headers on every request:

- `Authorization: Bearer <access token>`, or `Authorization: Bearer <personal MCP token>` (see
  [Personal MCP tokens](mcp-tokens.md)), or `Authorization: Bearer <OAuth access token>` (see
  [OAuth sign-in](mcp-oauth.md)), or `X-API-Key: <key>` (never an `Authorization` and an
  `X-API-Key` header together), and
- with `organizations` on, the organization header (`X-Organization` unless `ORGANIZATION_HEADER` changes it).
  A personal token already names its organization, so the header is optional with one.

How the door answers:

- **Only POST is served.** The door is stateless and answers with JSON; there is no event stream and no
  session. Any other method gets `405` with `Allow: POST`.
- **The ASGI lifespan must run.** The door starts the SDK's session manager in the app's lifespan. A server
  started with lifespan events off (`uvicorn --lifespan off`, for instance) answers `/mcp` with `503` and the
  error code `unavailable` ("Service unavailable"), and logs why on the `bast.mcp` logger. Serve the app with
  lifespan events on, which is how ASGI servers run by default.
- **A dropped connection does not cancel the call.** As on REST, a client that disconnects or times out does
  not stop the action: it runs to the end and commits. Treat a timeout as an unknown outcome, not a failure.
  Retrying a call that mutates can repeat its effect (a second order, a second charge), so check the result
  first, or leave retry-unsafe actions off the door.

## Signing in with OAuth (ChatGPT, Claude workspaces)

Some clients cannot be given a header to send; they sign a person in with OAuth. Turn on the `oauth` feature
(`features = [..., "mcp", "oauth"]`, `pip install "Bast[oauth]"`, and the settings `APP_URL`, the public https
URL of the app, and `OAUTH_CONSENT_URL`, the page of your own front end where a person approves a client) and
the app becomes its own authorization server for `/mcp`. The feature serves no page and sets no cookie: your
front end renders the consent page, which shows the client's name, the host it redirects to and the organization
(with a warning for `localhost`), and calls Bast's consent actions to approve or deny. The client then acts as
the person who approved it, with their rights, until they disconnect it. A person should approve only a
sign-in they started themselves.

Two effects on this page's rules: with `oauth` on, a request to `/mcp` with no `Authorization` and no
`X-API-Key` header is answered `401` with a `WWW-Authenticate` challenge, so anonymous MCP use is not possible
and a custom header scheme no longer works on its own; and a refresh token used twice ends the connection.
Everything else, from the consent page's contract and a worked example to listing and disconnecting, is on
[OAuth sign-in for MCP clients](mcp-oauth.md).

## Errors

A client error comes back as a **tool error** (`isError: true`) whose text is the REST error body, with
REST's code and safe details: `validation_error` for a bad argument, `not_found` (also for an unknown tool
name or another organization's record), `forbidden`, `unauthenticated`, and the rest. `busy` is returned
as it is, with `{"retry_after": N}` in `details` (the seconds REST sends as `Retry-After`), so a client may
retry. Any other server-side error is `internal_error` with the message "Internal server error": its real
message is logged on the `bast.mcp` logger and never sent. A request that is not valid MCP at all is the
SDK's protocol error, not a tool error. Two of those the door answers itself, with fixed bodies that never
echo what the client sent:

- A body that is a JSON-RPC envelope but malformed (not an object, a batch, a `method` that is not a string,
  an `id` that is not a string or integer, a `jsonrpc` other than `"2.0"`, `params` that are not an object)
  gets `400` with `{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid Request"}}`.
- A body that is not parsable JSON gets `400` with
  `{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"Parse error"}}`.
- A body nested more than `REQUEST_MAX_JSON_DEPTH` arrays and objects deep (64) gets `400` before it is decoded, with
  `{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"Parse error","data":{"code":"bad_request","max_depth":64}}}`.

A body over `REQUEST_MAX_BYTES` (1 MiB by default) gets `413`, refused on its `Content-Length` before a
byte is read or the moment it passes the cap, with
`{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Request body too large","data":{"code":"too_large","max_bytes":1048576}}}`.
It is not audited: no caller is known yet.

## Audit

An audited tool call is an audit entry like any other, with `via = "tool"`, so an agent's changes are told
apart from a person's REST calls. A refused caller (bad credentials) is audited too. The actor is the
caller's own: the user or API key, never a separate "agent" actor (for an expired token or an inactive user
the actor is anonymous). For a call made with a personal MCP token, the entry's `credential` column holds the
token's name ("Claude on my laptop"), and for a call made through an [OAuth connection](mcp-oauth.md#audit)
the client's name and the host of its `client_id` (`ChatGPT (chatgpt.com)`), so you can tell which client
acted; for any other call `credential` is empty. [Personal MCP tokens](mcp-tokens.md#audit) says which refusals record the name. See [Audit](audit.md).

## Security considerations

- **An agent has the rights of the credentials it holds.** Every policy, organization check and
  validation still applies; nothing is skipped because the caller is an agent. Mark only what you would
  let that person do through REST, and read [AI safety](../ai-safety.md) for which actions to keep off
  the door.
- **A foreign `Origin` is refused.** A request that carries an `Origin` header which is not the origin of
  `APP_URL` (scheme, host and port; scheme and host compared without case, default ports normalised) gets
  `403` with the error code `forbidden` and the message "Origin not allowed". A request with no `Origin`,
  which is what command-line and desktop MCP clients send, is not affected. Two consequences: a
  browser-based MCP client served from another origin is refused, and an `APP_URL` that is wrong or is not an
  http(s) URL refuses every request that carries an `Origin`. Set `APP_URL` to the address people really use.
- **Host checks are yours.** As with REST, the door does no `Host` header (DNS-rebinding) checking; do it
  where you terminate requests (your reverse proxy or server) if the app can be reached from a browser's
  network. The `Origin` check above is the only request-origin check the door makes.
- **Use TLS:** the credentials travel in the headers.

## Not built yet

A mutating tool runs straight away: there is **no approval step** and no pending requests, and no
read-only or per-tool permission on a credential. MCP resources and prompts are not served, only tools.
A client that cannot send a header signs in with [OAuth](mcp-oauth.md), which has no rate limiting of its own
and no dynamic client registration. See [AI safety](../ai-safety.md) for what to mark and what to keep off
the door.

## Common errors

`Bast(...)` checks the tools when the app is built, so a tool is never silently missing:

| Mistake | What Bast says (abridged) |
|---|---|
| A marked action whose feature is off | `Action 'send_receipt' is marked tool = True but is not served: it needs the 'mail' feature (turn 'mail' on or remove tool = True)` |
| A marked action a feature that is on excludes | `... the 'organizations' feature excludes it (turn 'organizations' off or remove tool = True)` |
| A tool name MCP does not allow | `... its name is not a valid tool name: use 1 to 128 characters from A-Z, a-z, 0-9, _, . and - (set a name)` |
| `tool_description` without `tool = True`, or `tool = True` with `internal` | an error naming the action |
| `Meta.tools` outside `Meta.expose` | an error naming the model and the operation |
| `mcp` on without its extra | `'mcp' needs: pip install 'Bast[mcp]'` |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `MCP_TOKEN_DEFAULT_TTL_DAYS` | `90` | days a [personal MCP token](mcp-tokens.md) lasts when created without `expires_in_days` (`mcp` with `auth`); must be 1 to 3650 |
| `MCP_TOKEN_MAX_PER_USER` | `25` | live tokens one user may hold, per organization with `organizations` (`mcp` with `auth`); must be 1 to 1000 |

`OAUTH_CONSENT_URL` and `OAUTH_CONNECTIONS_MAX_PER_USER` are the settings of the [`oauth` feature](mcp-oauth.md#settings).

The path is fixed at `/mcp`. The door also reads `APP_URL` (for the `Origin` check) and, with
`organizations` on, `ORGANIZATION_HEADER`.

## Related

- Reference: [MCP](../reference/mcp.md), [the kernel](../reference/bast.md) (`Action.tool`,
  `Action.tool_description`).
- Concepts: [AI safety](../ai-safety.md), [the action pipeline](../architecture/action-pipeline.md),
  [REST, GraphQL, MCP and WebSocket doors](../architecture/doors.md), [actions](../actions.md), [models](../models.md).
- Features: [personal MCP tokens](mcp-tokens.md), [auth](auth.md), [organizations](organizations.md),
  [audit](audit.md).
